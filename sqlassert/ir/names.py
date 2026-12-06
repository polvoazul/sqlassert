"""The names of a derived table's columns, when some repeat.

A derived table (a subquery, CTE, view or aliased join) keeps each column's
name as written, so a name may repeat. DuckDB renames the repeats: `SELECT *
FROM (SELECT a.k, b.k, b.k_1 ...) s` has the columns `k, k_1, k_1_1`, so
`s.k_1` is `b.k` and `b.k_1` is `s.k_1_1`. Another engine rejects the
reference. Best effort, the same in every dialect (ADR 0008): a repeated name
binds its first column, and warns; `may_be_renamed` says which names cannot be
trusted to bind at all, every `<repeated>_<digits>`. A repeat is reached by
no name: a star carries it on by itself.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Iterable, Sequence

from sqlassert.ir.model import OutputColumn


def repeated_names(names: Iterable[str]) -> frozenset[str]:
    """The lower-case names `names` repeat."""
    counts = Counter(name.lower() for name in names)
    return frozenset(name for name, count in counts.items() if count > 1)


# How every name an engine may give a repeat ends (`may_be_renamed`).
_RENAMED_SUFFIX = re.compile(r"[_:][0-9]+$")


def may_be_renamed(repeated: Iterable[str], name: str) -> bool:
    """Whether `name` is of the form `<repeated>_<digits>...`: one an engine may
    give a repeat of `repeated` (`k_1`, `k_2`, or `k_1_1` when `k_1` was taken;
    SQLite's is `k:1`)."""
    return has_rename_suffix(name) and any(re.fullmatch(re.escape(base) + r"([_:][0-9]+)+", name.lower()) for base in repeated)


def has_rename_suffix(name: str) -> bool:
    """Whether `name` ends as an engine's rename of a repeat does (`_1`, `:1`):
    a name that does not is no rename, whatever is repeated."""
    return _RENAMED_SUFFIX.search(name) is not None


def nameable(columns: Sequence[OutputColumn]) -> tuple[OutputColumn, ...]:
    """The columns of one relation a marker can name unambiguously: named, not
    a name the relation repeats (the first of a repeat included), and not one
    an engine may have given a repeat."""
    repeated = repeated_names(column.name for column in columns)
    return tuple(
        column for column in columns
        if column.name and column.name.lower() not in repeated and not may_be_renamed(repeated, column.name)
    )


def named_columns(columns: Sequence[OutputColumn], names: Iterable[str]) -> tuple[dict[str, OutputColumn], list[str], list[str]]:
    """How a Property Marker, or a test bound as one, names columns of one
    relation: each name that names one column, lower-case, with it; the names
    that are ambiguous (repeated, or one an engine may give a repeat); and
    those that name no column."""
    repeated = repeated_names(column.name for column in columns)
    by_name = {column.name.lower(): column for column in columns}
    found: dict[str, OutputColumn] = {}
    ambiguous: list[str] = []
    unknown: list[str] = []
    for name in names:
        if name.lower() in repeated or may_be_renamed(repeated, name):
            ambiguous.append(name)
        elif name.lower() in by_name:
            found[name.lower()] = by_name[name.lower()]
        else:
            unknown.append(name)
    return found, ambiguous, unknown
