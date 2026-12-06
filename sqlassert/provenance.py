"""Source locations for semantic elements and diagnostics.

Origins hold plain values so that no SQLGlot node or connection can escape
through reporting.
"""

from __future__ import annotations

from bisect import bisect_right
from collections.abc import Callable
from dataclasses import dataclass
from functools import lru_cache


SQL = "sql"
# The SQLGlot meta key of a node that is not the SQL's (a CHECK a catalog
# declares with its table): its Origin, which diagnostics about it carry.
ORIGIN_META = "origin"


@dataclass(frozen=True, order=True)
class Span:
    """A region of SQL text: where a Property Marker is written. Spans order by position.

    Lines and columns count from 1, columns in characters; `end_column` is
    one past the region's last character, as SARIF's `endColumn`.
    """

    line: int
    column: int
    end_line: int
    end_column: int

    @classmethod
    def of(cls, sql: str, start: int, end: int) -> Span:
        """The region of `sql[start:end]`."""
        line, column = _position(sql, start)
        end_line, end_column = _position(sql, end)
        return cls(line, column, end_line, end_column)


def _position(sql: str, offset: int) -> tuple[int, int]:
    starts = _line_starts(sql)
    line = bisect_right(starts, offset)
    return line, offset - starts[line - 1] + 1


@lru_cache(maxsize=8)
def _line_starts(sql: str) -> tuple[int, ...]:
    """The offset each line of `sql` starts at: a span's line by bisection,
    not by counting the newlines before it (a Program's text is long)."""
    starts = [0]
    index = sql.find("\n")
    while index >= 0:
        starts.append(index + 1)
        index = sql.find("\n", index + 1)
    return tuple(starts)


@dataclass(frozen=True, eq=False)
class Origin:
    """A SQL source span or catalog fact that a semantic element arose from.

    `line` is the first source line, when known; `span` the exact region,
    when the element is a Property Marker or a relation an explanation points
    at: a JOIN, a FROM item, a CTE's name (its `line` is then `line`).

    `written` is the text, or what renders it: lowering gives every node an
    Origin, and only those a report reads need their SQL written out
    (`detail`, rendered once).
    """

    kind: str
    written: str | Callable[[], str]
    line: int | None = None
    span: Span | None = None

    @property
    def detail(self) -> str:
        if not isinstance(self.written, str):
            object.__setattr__(self, "written", self.written())
        assert isinstance(self.written, str)
        return self.written

    def _key(self) -> tuple[str, str, int | None, Span | None]:
        return self.kind, self.detail, self.line, self.span

    def __eq__(self, other: object) -> bool:
        return isinstance(other, Origin) and self._key() == other._key()

    def __hash__(self) -> int:
        return hash(self._key())

    @classmethod
    def marked(cls, detail: str, span: Span) -> Origin:
        """The Origin of something a Property Marker at `span` asserts or reports."""
        return cls(SQL, detail, span.line, span)


@dataclass(frozen=True)
class AttachmentSite:
    """Where a Property Marker for one JOIN or Select Expression is written.

    `offset` indexes the SQL text: a join marker is inserted there, before the
    join's first keyword; a trailing column marker is appended there, after
    the Select Expression's last token. `label` names what the site marks
    (`JOIN users AS u`, `view v`, `CTE c`, `subquery s`, `Root Select`);
    anonymous Select Expressions share a label and are told apart by `line`.
    """

    label: str
    line: int
    offset: int
    trailing: bool
