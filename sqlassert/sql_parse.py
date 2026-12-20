"""Parse SQL text into a SQL Program: Create Statements plus at most one Root
Select, with join markers resolved onto the joins they mark, column markers
resolved onto the Select Expressions they follow, and case markers resolved
onto the simple `CASE` expressions they precede.

The marker is real syntax, not a comment we go looking for: a custom dialect
tokenizes `/**ASSERT UNIQUE**/` as a token of its own and the join rule consumes it, so
the grammar is what requires a marker to sit immediately before its join. The
span is then recorded on the `Join` node, and nothing downstream re-reads SQL
text. `/**ASSERT EXHAUSTIVE**/` is likewise a primary expression of its own
that must continue with `CASE`. SQLGlot objects stop at this boundary; only the IR parser reads them.
"""

from __future__ import annotations
from dataclasses import dataclass
from functools import lru_cache
from typing import Literal, NamedTuple
import enum
import re

from sqlglot import Expr, exp
from sqlglot.dialects.dialect import Dialect
from sqlglot.errors import ParseError, SqlglotError
from sqlglot.tokens import Token, TokenType

from sqlassert import diagnostics as diag
from sqlassert.diagnostics import Diagnostic
from sqlassert.ir.model import LiteralValue
from sqlassert.provenance import SQL, Origin, Span

# Where a resolved assertion is recorded on its Join node, and which join marker it was.
_ASSERTED_AT = "sqlassert.asserted_at"
_JOIN_MARKER_KIND = "sqlassert.join_marker_kind"

# A comment opening with `/**` is how an author writes an assertion or a
# Property Declaration.
# `/**/` is an empty comment, not the start of a marker.
_MARKER_SHAPED = re.compile(r"/\*\*(?!/).*?\*/", re.DOTALL)


def _marker_shapes(sql: str, tokens: list[Token] | None = None) -> list[re.Match[str]]:
    """Every `/**...*/` span written as SQL: not inside a `--` comment or a
    quoted string or identifier. A `--` comment is how an author switches a
    marker off; text in quotes is data. Offsets are those of `sql`."""
    masked = list(sql)
    for token in tokens or ():
        if token.token_type in (TokenType.HEREDOC_STRING, TokenType.RAW_STRING):
            masked[token.start:token.end + 1] = (" " if char != "\n" else char for char in sql[token.start:token.end + 1])
    sql = "".join(masked)
    index, quote = 0, None
    while index < len(sql):
        char = sql[index]
        if quote:
            if char == quote:
                if sql.startswith(quote * 2, index):  # an escaped quote
                    masked[index] = masked[index + 1] = " "
                    index += 2
                    continue
                quote = None
            elif char != "\n":
                masked[index] = " "
        elif char in "'\"":
            quote = char
        elif sql.startswith("/*", index):
            end = sql.find("*/", index + 2)
            index = len(sql) if end < 0 else end + 2
            continue
        elif sql.startswith("--", index):
            end = sql.find("\n", index)
            end = len(sql) if end < 0 else end
            masked[index:end] = " " * (end - index)
            index = end
            continue
        index += 1
    text = "".join(masked)
    return [match for match in _MARKER_SHAPED.finditer(text)]


class SqlassertToken(enum.Enum):
    """Token types sqlassert adds to a dialect.

    Deliberately a plain Enum: SQLGlot's own `TokenType` is an `IntEnum`, so a
    member of ours sharing its integer value would compare equal to a real token
    type and be swallowed by SQLGlot's keyword sets. A plain member can equal
    nothing but itself, which also means no rule but ours can consume it.
    """

    SQLASSERT_UNIQUE = enum.auto()
    SQLASSERT_MANY_TO_ONE = enum.auto()
    SQLASSERT_ONE_TO_MANY = enum.auto()
    SQLASSERT_ONE_TO_ONE = enum.auto()
    SQLASSERT_EXACTLY_ONE = enum.auto()
    SQLASSERT_EXHAUSTIVE = enum.auto()
    SQLASSERT_UNIQUE_SET_OPEN = enum.auto()
    SQLASSERT_NON_NULL_UNIQUE_SET_OPEN = enum.auto()
    SQLASSERT_DECLARED_UNIQUE_SET_OPEN = enum.auto()
    SQLASSERT_DECLARED_NON_NULL_UNIQUE_SET_OPEN = enum.auto()
    SQLASSERT_NOT_NULL_OPEN = enum.auto()
    SQLASSERT_DECLARED_NOT_NULL_OPEN = enum.auto()
    SQLASSERT_NOT_NULL_ELEMENTS_OPEN = enum.auto()
    SQLASSERT_DECLARED_NOT_NULL_ELEMENTS_OPEN = enum.auto()
    SQLASSERT_FOREIGN_KEY_OPEN = enum.auto()
    SQLASSERT_DECLARED_FOREIGN_KEY_OPEN = enum.auto()
    SQLASSERT_DETERMINES_OPEN = enum.auto()
    SQLASSERT_DECLARED_DETERMINES_OPEN = enum.auto()
    SQLASSERT_ENUM_OPEN = enum.auto()
    SQLASSERT_DECLARED_ENUM_OPEN = enum.auto()
    SQLASSERT_MARKER_CLOSE = enum.auto()


# Every marker sqlassert understands, and the token each becomes. The single
# source of truth for the join markers and the fixed opening/closing
# literals of a column marker: the dialect tokenizes exactly these, and
# `_unrecognized_markers` reports anything else shaped like one.
#
# `ASSERT` asks for a proof; `DECLARE` states a trusted Property Declaration.
# A column marker -- `/**ASSERT UNIQUE(col, ...)**/`, `/**ASSERT NOT NULL(...)**/`,
# `/**DECLARE NOT NULL UNIQUE(...)**/`, and the rest of `_COLUMN_MARKER_OPENS` --
# carries a variable column list, so unlike the join marker it cannot be one
# fixed `KEYWORDS` literal: only its open and close are fixed text; the column
# list between them is ordinary SQL, parsed with the parser's own
# identifier-list machinery once the open token is matched
# (`_Parser._parse_select_query` below). A Foreign Key marker continues its
# column list with `REFERENCES relation(col, ...)`, pairing columns by position:
# `/**ASSERT FOREIGN KEY(a, b) REFERENCES t(x, y)**/`. A Functional Dependency
# marker splits its list with `->`: `/**ASSERT DETERMINES(a, b -> c)**/`. An
# Enumerated Domain marker names one column and the literals its non-null
# values are drawn from: `/**ASSERT ENUM(status IN ('new', 'paid'))**/`.
# `/**ASSERT EXHAUSTIVE**/` is written inside an expression, immediately
# before the simple `CASE` it marks.
MARKERS = {
    "/**ASSERT UNIQUE**/": SqlassertToken.SQLASSERT_UNIQUE,
    "/**ASSERT NOT MANY TO MANY**/": SqlassertToken.SQLASSERT_UNIQUE,
    "/**ASSERT MANY TO ONE**/": SqlassertToken.SQLASSERT_MANY_TO_ONE,
    "/**ASSERT ONE TO MANY**/": SqlassertToken.SQLASSERT_ONE_TO_MANY,
    "/**ASSERT ONE TO ONE**/": SqlassertToken.SQLASSERT_ONE_TO_ONE,
    "/**ASSERT EXACTLY ONE**/": SqlassertToken.SQLASSERT_EXACTLY_ONE,
    "/**ASSERT EXHAUSTIVE**/": SqlassertToken.SQLASSERT_EXHAUSTIVE,
    "/**ASSERT UNIQUE(": SqlassertToken.SQLASSERT_UNIQUE_SET_OPEN,
    "/**ASSERT NOT NULL UNIQUE(": SqlassertToken.SQLASSERT_NON_NULL_UNIQUE_SET_OPEN,
    # `KEY` is a convenience alias for `NOT NULL UNIQUE`: strictly a non-null
    # superkey, since minimality is not proved, and a relation may carry several.
    "/**ASSERT KEY(": SqlassertToken.SQLASSERT_NON_NULL_UNIQUE_SET_OPEN,
    "/**ASSERT NOT NULL(": SqlassertToken.SQLASSERT_NOT_NULL_OPEN,
    "/**DECLARE UNIQUE(": SqlassertToken.SQLASSERT_DECLARED_UNIQUE_SET_OPEN,
    "/**DECLARE NOT NULL UNIQUE(": SqlassertToken.SQLASSERT_DECLARED_NON_NULL_UNIQUE_SET_OPEN,
    "/**DECLARE KEY(": SqlassertToken.SQLASSERT_DECLARED_NON_NULL_UNIQUE_SET_OPEN,
    "/**DECLARE NOT NULL(": SqlassertToken.SQLASSERT_DECLARED_NOT_NULL_OPEN,
    "/**ASSERT NOT NULL ELEMENTS(": SqlassertToken.SQLASSERT_NOT_NULL_ELEMENTS_OPEN,
    "/**DECLARE NOT NULL ELEMENTS(": SqlassertToken.SQLASSERT_DECLARED_NOT_NULL_ELEMENTS_OPEN,
    "/**ASSERT FOREIGN KEY(": SqlassertToken.SQLASSERT_FOREIGN_KEY_OPEN,
    "/**DECLARE FOREIGN KEY(": SqlassertToken.SQLASSERT_DECLARED_FOREIGN_KEY_OPEN,
    "/**ASSERT DETERMINES(": SqlassertToken.SQLASSERT_DETERMINES_OPEN,
    "/**DECLARE DETERMINES(": SqlassertToken.SQLASSERT_DECLARED_DETERMINES_OPEN,
    "/**ASSERT ENUM(": SqlassertToken.SQLASSERT_ENUM_OPEN,
    "/**DECLARE ENUM(": SqlassertToken.SQLASSERT_DECLARED_ENUM_OPEN,
    "**/": SqlassertToken.SQLASSERT_MARKER_CLOSE,
}

type JoinMarkerKind = Literal["unique-join", "many-to-one-join", "one-to-many-join", "one-to-one-join", "exactly-one-join"]
type ColumnMarkerKind = Literal[
    "unique", "key", "not-null", "not-null-elements", "foreign-key", "determines", "enum",
    "declared-unique", "declared-key", "declared-not-null", "declared-not-null-elements", "declared-foreign-key",
    "declared-determines", "declared-enum",
]

# The join markers, written immediately before a JOIN, and the kind each states.
# The cardinality words read in FROM order: the left input is everything
# before the join, the right its joined source. "unique-join" (`UNIQUE`, or
# `NOT MANY TO MANY`) repeats rows of at most one input; "many-to-one-join"
# none of the left's, "one-to-many-join" none of the right's, "one-to-one-join"
# neither's; "exactly-one-join" matches every left row exactly once.
JOIN_MARKER_KINDS: dict[SqlassertToken, JoinMarkerKind] = {
    SqlassertToken.SQLASSERT_UNIQUE: "unique-join",
    SqlassertToken.SQLASSERT_MANY_TO_ONE: "many-to-one-join",
    SqlassertToken.SQLASSERT_ONE_TO_MANY: "one-to-many-join",
    SqlassertToken.SQLASSERT_ONE_TO_ONE: "one-to-one-join",
    SqlassertToken.SQLASSERT_EXACTLY_ONE: "exactly-one-join",
}

# How diagnostics name each join marker kind.
JOIN_MARKER_NOUNS: dict[JoinMarkerKind, str] = {
    "unique-join": "unique join", "many-to-one-join": "many to one join", "one-to-many-join": "one to many join",
    "one-to-one-join": "one to one join", "exactly-one-join": "exactly one join",
}

# The markers written as one fixed literal: the join markers and the case marker.
_FIXED_MARKER_TOKENS = frozenset({*JOIN_MARKER_KINDS, SqlassertToken.SQLASSERT_EXHAUSTIVE})

# Where a resolved case marker's span is recorded on its `Case` node.
_EXHAUSTIVE_AT = "sqlassert.exhaustive_at"

# The open literals of a column marker, and the kind each one states --
# "unique" is a nullable-tolerant Unique Set, "key" the stricter
# Non-Null Unique Set, "not-null" non-nullness of every listed column,
# "not-null-elements" that no listed column's value has a NULL element, and
# "foreign-key" a Foreign Key from the listed columns, "determines" a Functional
# Dependency from the columns before `->` to those after, "enum" an Enumerated
# Domain of the one column before `IN`. A "declared-" kind states
# the same Property as a trusted declaration.
_COLUMN_MARKER_OPENS: dict[str, ColumnMarkerKind] = {
    "/**ASSERT UNIQUE(": "unique",
    "/**ASSERT NOT NULL UNIQUE(": "key",
    "/**ASSERT KEY(": "key",
    "/**ASSERT NOT NULL(": "not-null",
    "/**DECLARE UNIQUE(": "declared-unique",
    "/**DECLARE NOT NULL UNIQUE(": "declared-key",
    "/**DECLARE KEY(": "declared-key",
    "/**DECLARE NOT NULL(": "declared-not-null",
    "/**ASSERT NOT NULL ELEMENTS(": "not-null-elements",
    "/**DECLARE NOT NULL ELEMENTS(": "declared-not-null-elements",
    "/**ASSERT FOREIGN KEY(": "foreign-key",
    "/**DECLARE FOREIGN KEY(": "declared-foreign-key",
    "/**ASSERT DETERMINES(": "determines",
    "/**DECLARE DETERMINES(": "declared-determines",
    "/**ASSERT ENUM(": "enum",
    "/**DECLARE ENUM(": "declared-enum",
}

# Column marker kinds that are Property Declarations rather than Assertions.
DECLARED_KINDS: frozenset[ColumnMarkerKind] = frozenset({
    "declared-unique", "declared-key", "declared-not-null", "declared-not-null-elements", "declared-foreign-key",
    "declared-determines", "declared-enum",
})

# Column marker kinds followed by `REFERENCES relation(col, ...)`.
FOREIGN_KEY_KINDS: frozenset[ColumnMarkerKind] = frozenset({"foreign-key", "declared-foreign-key"})

# Column marker kinds whose list is `determinant -> dependent`.
DETERMINES_KINDS: frozenset[ColumnMarkerKind] = frozenset({"determines", "declared-determines"})

# Column marker kinds whose list is `column IN (literal, ...)`.
ENUM_KINDS: frozenset[ColumnMarkerKind] = frozenset({"enum", "declared-enum"})

# How diagnostics name each column marker kind.
MARKER_NOUNS: dict[ColumnMarkerKind, str] = {
    "unique": "unique set assertion",
    "key": "not null unique assertion",
    "not-null": "not null assertion",
    "declared-unique": "unique set declaration",
    "declared-key": "not null unique declaration",
    "declared-not-null": "not null declaration",
    "not-null-elements": "not null elements assertion",
    "declared-not-null-elements": "not null elements declaration",
    "foreign-key": "foreign key assertion",
    "declared-foreign-key": "foreign key declaration",
    "determines": "functional dependency assertion",
    "declared-determines": "functional dependency declaration",
    "enum": "enum assertion",
    "declared-enum": "enum declaration",
}

# Where resolved column markers are recorded on its Select node.
_COLUMN_MARKERS_AT = "sqlassert.unique_set_asserted_at"

# The source offset and line at which a marker for this Join, Select, or simple
# CASE would be written: a join marker right before the join's first keyword, a
# column marker right after the Select's last token, a case marker right before
# CASE. `suggest` pastes markers there.
_MARKER_POSITION = "sqlassert.marker_position"

# Where a Join, Select, query clause (WHERE, GROUP BY, HAVING, ORDER BY,
# LIMIT, ...), function call or plain DISTINCT is written: its `(start, end)` source offsets,
# from its first token to its last (a Select's start only, recorded as
# `(start, start)`: its end is its marker position). Rewrites place their
# edits from these and the token stream (`edits.py`).
_SPAN = "sqlassert.span"
_WRITTEN_AT = "sqlassert.written_at"

# Tokens that end a set operation's operand but not the query: another
# operator, or the parenthesis around the operand.
_OPERAND_END_TOKENS = {TokenType.UNION, TokenType.INTERSECT, TokenType.EXCEPT, TokenType.R_PAREN}

_COLUMN_MARKER_OPEN_TOKENS = {
    MARKERS[open_]: kind for open_, kind in _COLUMN_MARKER_OPENS.items()
}


_INTEGER = re.compile(r"\d+")
_DECIMAL = re.compile(r"\d+\.\d*|\.\d+")
_EXPONENT = re.compile(r"(\d+\.?\d*|\.\d+)[eE][+-]?\d+")


def written_sql(node: Expr, dialect: str) -> str:
    """`node` as SQL, `x IS NOT NULL` spelled so: SQLGlot parses it as
    `NOT x IS NULL` and most dialects write it back that way."""
    if node.find(exp.Not) is None:
        return node.sql(dialect=dialect)
    return node.transform(_is_not_null).sql(dialect=dialect)


def _is_not_null(node: Expr) -> Expr:
    if isinstance(node, exp.Not) and isinstance(node.this, exp.Is) and not node.this.args.get("negate"):
        return exp.Is(this=node.this.this.copy(), expression=node.this.expression.copy(), negate=True)
    return node


def literal_value(expression: Expr) -> LiteralValue | None:
    """The typed value of a string, numeric, or boolean literal, or None for
    any other expression. A numeric literal may be negated."""
    if isinstance(expression, exp.Boolean):
        return LiteralValue(type="boolean", text="TRUE" if expression.this else "FALSE")
    if isinstance(expression, exp.Literal) and expression.is_string:
        return LiteralValue(type="string", text=expression.this)
    negative = isinstance(expression, exp.Neg)
    number = expression.this if negative else expression
    if not isinstance(number, exp.Literal) or number.is_string:
        return None
    text: str = number.this
    if _INTEGER.fullmatch(text):
        # Leading zeros change neither the value nor the SQL type.
        text = str(int(text))
        negative = negative and text != "0"
    elif _EXPONENT.fullmatch(text):
        text = text.lower()
    elif not _DECIMAL.fullmatch(text):
        return None
    return LiteralValue(type="numeric", text="-" + text if negative else text)


class ColumnMarker(NamedTuple):
    """One column marker as written: `kind` is a value of `_COLUMN_MARKER_OPENS`.

    A Foreign Key marker also names the referenced relation, as written, and
    its referenced columns, paired with `columns` by position. A Functional
    Dependency marker's `columns` are its determinant and `dependent` the
    columns after `->`. An Enumerated Domain marker's one column is `columns`
    and its distinct typed literals, in the order written, are `values`.
    """

    kind: ColumnMarkerKind
    columns: tuple[str, ...]
    span: Span
    referenced_relation: str | None = None
    referenced_columns: tuple[str, ...] = ()
    dependent: tuple[str, ...] = ()
    values: tuple[LiteralValue, ...] = ()


class UnattachedMarker(ParseError):
    """A marker that does not mark a join."""

    def __init__(self, message: str, span: Span, text: str) -> None:
        super().__init__(message)
        self.span = span
        self.text = text


# Dialects whose set operators share one precedence, read left to right. The
# others follow the standard: INTERSECT binds tighter than UNION and EXCEPT.
_FLAT_SET_OPERATION_DIALECTS = frozenset({"oracle"})


def _intersect_first(chain: Expr | None) -> Expr | None:
    """A left-to-right chain of set operations, with INTERSECT bound first.

    SQLGlot reads `a UNION ALL b INTERSECT c` as `(a UNION ALL b) INTERSECT c`;
    standard SQL (and DuckDB, Postgres) means `a UNION ALL (b INTERSECT c)`.
    Only the chain's left spine is flattened: a parenthesized operand is a
    Subquery and keeps its own grouping. ORDER BY and LIMIT stay on the top.
    """
    if not isinstance(chain, exp.SetOperation):
        return chain
    operations: list[exp.SetOperation] = []
    node: Expr = chain
    while isinstance(node, exp.SetOperation):
        operations.append(node)
        node = node.this
    operations.reverse()
    if not any(isinstance(operation, exp.Intersect) for operation in operations[1:]) or all(
        isinstance(operation, exp.Intersect) for operation in operations
    ):
        return chain
    modifiers = {key: chain.args[key] for key in chain.args if key not in {"this", "expression", "distinct", "by_name", "side", "kind", "on"} and chain.args[key] is not None}
    for key in modifiers:
        chain.set(key, None)
    # Fold each INTERSECT into its left neighbour's right operand, then chain the rest left to right.
    terms: list[Expr] = [node]
    joiners: list[exp.SetOperation] = []
    for operation in operations:
        right = operation.expression
        if isinstance(operation, exp.Intersect):
            operation.set("this", terms[-1])
            operation.set("expression", right)
            terms[-1] = operation
        else:
            terms.append(right)
            joiners.append(operation)
    result = terms[0]
    for operation, right in zip(joiners, terms[1:]):
        operation.set("this", result)
        operation.set("expression", right)
        result = operation
    for key, value in modifiers.items():
        result.set(key, value)
    return result


@lru_cache(maxsize=None)
def sqlassert_dialect(base: str) -> type[Dialect]:
    """The named dialect, plus Property Markers as real syntax.

    Cached because SQLGlot registers every dialect class by name, so one class
    per base dialect must be built once rather than per analysis.
    """
    parent = type(Dialect.get_or_raise(base))

    # `Dialect` does not declare `Tokenizer`/`Parser` as class attributes --
    # every concrete dialect sets its own, so the base class's static type
    # cannot know they exist. This is exactly the private-API coupling
    # documented below, not a type worth narrowing further.
    class _Tokenizer(parent.Tokenizer):  # ty: ignore[missing-attribute]
        KEYWORDS = {**parent.Tokenizer.KEYWORDS, **MARKERS}  # ty: ignore[missing-attribute]

    # This hooks SQLGlot's private API: `Tokenizer.KEYWORDS`, `_parse_join`,
    # `_match`, `_prev`, `_curr`. It is the best seam available — SQLGlot exposes
    # no public way to extend a grammar — and it is deliberately preferred to the
    # alternatives we tried: rewriting the SQL before parsing, and matching
    # markers to joins ourselves by source offset. Both of those put the
    # correctness of the marker-to-join mapping in our own code, where SQLGlot's
    # comment placement varies with aliasing, whitespace, and the preceding
    # predicate. Here the grammar decides, so it cannot drift out of step.
    #
    # The coupling breaks in two ways, and only one of them is safe by itself.
    # If `_parse_join` is renamed or changes arity, this override stops running,
    # the marker token is left with no rule to consume it, and parsing fails —
    # loudly, and with nothing proved. But if `KEYWORDS` stops applying, the
    # marker stays an ordinary comment and simply vanishes, which would leave a
    # program reporting as proved. `_unresolved_markers` exists for that case;
    # do not remove it, and do not add a fallback that carries on without the
    # hook.
    class _Parser(parent.Parser):  # ty: ignore[missing-attribute]
        # SQLGlot reads Spark's CAST as a TRY_CAST (Spark 3's default); with
        # ANSI mode on, Spark 4's default, a failed CAST raises (ADR 0006).
        STRICT_CAST = parent.Parser.STRICT_CAST or base == "spark"  # ty: ignore[missing-attribute]
        # The case marker is a primary expression of its own, so it attaches
        # to whatever expression follows it, which must be a simple CASE.
        PRIMARY_PARSERS = {
            **parent.Parser.PRIMARY_PARSERS,  # ty: ignore[missing-attribute]
            SqlassertToken.SQLASSERT_EXHAUSTIVE: lambda self, token: self._parse_exhaustive_case(token),
        }
        # Each query clause records where it is written (`_SPAN`).
        QUERY_MODIFIER_PARSERS = {
            token_type: _spanned_modifier(parse)
            for token_type, parse in parent.Parser.QUERY_MODIFIER_PARSERS.items()  # ty: ignore[missing-attribute]
        }

        def reset(self) -> None:
            super().reset()
            # The first token of each Select being parsed, innermost last.
            self._query_starts: list[Token | None] = []

        def expression(self, instance, token=None, comments=None):
            # A plain DISTINCT is built right after its keyword is consumed.
            if (
                isinstance(instance, exp.Distinct) and instance.args.get("on") is None and self._prev is not None
                and self._prev.token_type in self.DISTINCT_TOKENS
            ):
                instance.meta[_SPAN] = (self._prev.start, self._prev.end + 1)
            return super().expression(instance, token, comments)
        def _span(self, token: Token) -> Span:
            """Where `token` is written in the SQL being parsed."""
            return Span.of(self.sql, token.start, token.end + 1)

        def _misplaced_case_marker(self, marker: Token) -> UnattachedMarker:
            span = self._span(marker)
            return UnattachedMarker(
                f"the exhaustive assertion on line {span.line} is not followed by CASE; "
                "it must sit immediately before a simple CASE expression",
                span,
                marker.text,
            )

        def _parse_exhaustive_case(self, marker: Token) -> exp.Case:
            """The simple CASE a case marker precedes.

            Its WHEN values are distinct, non-null string, numeric, and boolean
            literals: each is compared with the operand, so an arm matches a
            domain member exactly when it is that literal.
            """
            span = self._span(marker)

            def malformed(problem: str) -> UnattachedMarker:
                return UnattachedMarker(f"the exhaustive assertion on line {span.line} {problem}", span, marker.text)

            if not self._match(TokenType.CASE):
                raise self._misplaced_case_marker(marker)
            case = self._parse_case()
            if not isinstance(case, exp.Case):
                raise self._misplaced_case_marker(marker)
            if case.this is None:
                raise malformed("marks a searched CASE; only a simple CASE operand WHEN value ... can be exhaustive")
            values: list[LiteralValue] = []
            for arm in case.args.get("ifs") or ():
                when = arm.this
                if isinstance(when, exp.Null):
                    raise malformed("has a WHEN NULL arm, which matches nothing; NOT NULL governs NULL")
                value = literal_value(when)
                if value is None:
                    raise malformed(f"has WHEN {when.sql(dialect=self.dialect)}, which is not a string, numeric, or boolean literal")
                if value in values:
                    raise malformed(f"lists WHEN {value.sql()} more than once")
                values.append(value)
            case.meta[_EXHAUSTIVE_AT] = span
            return case

        def _parse_case(self, *args, **kwargs):
            """Record where a simple CASE's marker would be written: right
            before its CASE keyword, already consumed here."""
            start = self._prev
            case = super()._parse_case(*args, **kwargs)
            if isinstance(case, exp.Case) and case.this is not None and start is not None:
                case.meta[_MARKER_POSITION] = (start.start, start.line)
            return case

        def _parse_join(self, *args, **kwargs):
            if self._curr is not None and self._curr.token_type is SqlassertToken.SQLASSERT_EXHAUSTIVE:
                raise self._misplaced_case_marker(self._curr)
            if self._curr is None or self._curr.token_type not in JOIN_MARKER_KINDS:
                start = self._curr
                join = super()._parse_join(*args, **kwargs)
                # A comma join has no JOIN keyword a marker could precede.
                if join is not None and start is not None and start.token_type is not TokenType.COMMA:
                    join.meta[_MARKER_POSITION] = (start.start, start.line)
                    if self._prev is not None:
                        join.meta[_SPAN] = (start.start, self._prev.end + 1)
                        join.meta[_WRITTEN_AT] = Span.of(self.sql, start.start, self._prev.end + 1)
                return join

            kind = JOIN_MARKER_KINDS[self._curr.token_type]
            self._advance()
            span = self._span(self._prev)
            unattached = UnattachedMarker(
                f"the {JOIN_MARKER_NOUNS[kind]} marker on line {span.line} is not followed by the JOIN keyword",
                span,
                self._prev.text,
            )

            # A comma join carries no JOIN keyword to mark, and multiplies rows
            # by definition. Marking one is a mistake, not an assertion.
            if self._curr is not None and self._curr.token_type is TokenType.COMMA:
                raise unattached

            start = self._curr
            join = super()._parse_join(*args, **kwargs)
            if join is None:
                raise unattached

            join.meta[_ASSERTED_AT] = span
            if start is not None and self._prev is not None:
                join.meta[_WRITTEN_AT] = Span.of(self.sql, start.start, self._prev.end + 1)
            join.meta[_JOIN_MARKER_KIND] = kind
            return join

        def _parse_select_query(self, *args, **kwargs):
            """Consume every trailing column marker immediately
            after building a Select node -- the one production common to a
            Root Select, a CTE definition, a view body, and a subquery, so a
            marker means the same thing regardless of which of these it sits
            on. Only fires on an actual `exp.Select`: this method is also
            reached, recursively, while wrapping a parenthesized derived table
            into an `exp.Subquery`, which has no trailing marker of its own to
            consume.
            """
            self._query_starts.append(self._curr)
            from_first = self._curr is not None and self._curr.token_type is TokenType.FROM
            try:
                result = self._parse_select_query_markers(*args, **kwargs)
            finally:
                self._query_starts.pop()
            if from_first:
                _hoist_from_first_joins(result)
            return result

        def _parse_select_query_markers(self, *args, **kwargs):
            result = super()._parse_select_query(*args, **kwargs)
            if not isinstance(result, exp.Select):
                return result
            right_operand = not kwargs.get("parse_set_operation", True)
            if right_operand:
                # A set operation's right operand: no set operation is tried after it.
                self._record_marker_position(result)
                # A marker after it marks it when another operator, or the
                # parenthesis closing it, follows; after the last token of the
                # query, it marks the whole query.
                index = self._index
                found = self._parse_column_markers()
                if found and not (self._curr is not None and self._curr.token_type in _OPERAND_END_TOKENS):
                    self._retreat(index)
                    found = []
                if found:
                    result.meta[_COLUMN_MARKERS_AT] = found
                return result

            found = self._parse_column_markers()
            if found:
                result.meta[_COLUMN_MARKERS_AT] = found

            # `super()._parse_select_query` already tried, and gave up, on
            # attaching a following UNION/INTERSECT/EXCEPT to this same
            # Select before returning -- its own last step runs before a
            # trailing marker exists to get in the way, so the marker token
            # sitting where it looked for a set-operation keyword reads as
            # "no set operation here". Now that the marker is consumed, retry:
            # a no-op if nothing follows, since `_parse_set_operations` only
            # advances the cursor on an actual match.
            return self._parse_set_operations(result) or result

        def _parse_column_markers(self) -> list[ColumnMarker]:
            """Every column marker at the cursor, consumed."""
            found: list[ColumnMarker] = []
            while self._curr is not None and self._curr.token_type in _COLUMN_MARKER_OPEN_TOKENS:
                kind = _COLUMN_MARKER_OPEN_TOKENS[self._curr.token_type]
                open_ = self._curr
                span = self._span(open_)
                self._advance()

                dependent: tuple[str, ...] = ()
                values: tuple[LiteralValue, ...] = ()
                if kind in DETERMINES_KINDS:
                    names, dependent = self._parse_marker_dependency(kind, span)
                elif kind in ENUM_KINDS:
                    names, values = self._parse_marker_domain(kind, span)
                else:
                    names = self._parse_marker_columns(kind, span)
                referenced_relation, referenced_columns = None, ()
                if kind in FOREIGN_KEY_KINDS:
                    referenced_relation, referenced_columns = self._parse_marker_reference(kind, span, len(names))
                if not self._match(SqlassertToken.SQLASSERT_MARKER_CLOSE):
                    raise UnattachedMarker(
                        f"the {MARKER_NOUNS[kind]} on line {span.line} is not closed with **/", span, self._prev.text
                    )

                whole = Span.of(self.sql, open_.start, self._prev.end + 1)
                found.append(ColumnMarker(kind, names, whole, referenced_relation, referenced_columns, dependent, values))
            if self._curr is not None and self._curr.token_type is SqlassertToken.SQLASSERT_EXHAUSTIVE:
                raise self._misplaced_case_marker(self._curr)
            return found

        def _parse_set_operations(self, this, *args, **kwargs):
            """Record where a Select ends: the first time set operations are
            tried after it, before any trailing marker is consumed. This is
            also the only point that sees the left member of a set operation
            as a Select of its own. The chain comes back with INTERSECT bound
            first, as the dialect reads it.
            """
            self._record_marker_position(this)
            result = super()._parse_set_operations(this, *args, **kwargs)
            result = result if base in _FLAT_SET_OPERATION_DIALECTS else _intersect_first(result)
            if isinstance(result, exp.SetOperation) and result is not this:
                # After the last token of the query: the whole query's markers.
                if self._prev is not None:
                    result.meta[_MARKER_POSITION] = (self._prev.end + 1, self._prev.line)
                found = self._parse_column_markers()
                if found:
                    result.meta[_COLUMN_MARKERS_AT] = found
            return result

        def _record_marker_position(self, this) -> None:
            if isinstance(this, exp.Select) and _MARKER_POSITION not in this.meta and self._prev is not None:
                this.meta[_MARKER_POSITION] = (self._prev.end + 1, self._prev.line)
                # Still inside the call that parsed it: its first token is on top.
                start = self._query_starts[-1] if self._query_starts else None
                if start is not None:
                    this.meta[_SPAN] = (start.start, start.start)

        def _parse_function(self, *args, **kwargs):
            start = self._curr
            function = super()._parse_function(*args, **kwargs)
            # A call written with parentheses: from its name to its `)`, or
            # to the IGNORE or RESPECT NULLS after it.
            if isinstance(function, Expr) and start is not None and self._prev is not None and self._prev is not start:
                function.meta[_SPAN] = (start.start, self._prev.end + 1)
            return function

        def _spanned(self, parse):
            """`parse(self)`'s `(key, clause)`, the clause's `_SPAN` recorded."""
            start = self._curr
            key, clause = parse(self)
            if isinstance(clause, Expr) and start is not None and self._prev is not None:
                clause.meta[_SPAN] = (start.start, self._prev.end + 1)
            return key, clause

        def _marker_identifier(self, identifier: exp.Identifier, span: Span) -> str:
            if base == "postgres" and identifier.quoted and identifier.name != identifier.name.lower():
                raise UnattachedMarker("case-sensitive quoted PostgreSQL identifiers are not supported", span, self._prev.text)
            return identifier.name

        def _parse_marker_columns(self, kind: ColumnMarkerKind, span: Span) -> tuple[str, ...]:
            """A marker's column list after its opening parenthesis, through the closing one."""
            columns = self._parse_csv(self._parse_id_var)
            if not columns:
                raise UnattachedMarker(f"the {MARKER_NOUNS[kind]} on line {span.line} names no columns", span, self._prev.text)
            names = tuple(self._marker_identifier(column, span) for column in columns)
            if len({name.lower() for name in names}) != len(names):
                raise UnattachedMarker(
                    f"the {MARKER_NOUNS[kind]} on line {span.line} names the same column more than once",
                    span,
                    self._prev.text,
                )
            if not self._match(TokenType.R_PAREN):
                raise UnattachedMarker(
                    f"the {MARKER_NOUNS[kind]} on line {span.line} is missing its closing parenthesis",
                    span,
                    self._prev.text,
                )
            return names

        def _parse_marker_dependency(self, kind: ColumnMarkerKind, span: Span) -> tuple[tuple[str, ...], tuple[str, ...]]:
            """`determinant -> dependent`, each a column list, through the closing parenthesis."""
            determinant = tuple(self._marker_identifier(column, span) for column in self._parse_csv(self._parse_id_var))
            if not determinant or not self._match(TokenType.ARROW):
                raise UnattachedMarker(
                    f"the {MARKER_NOUNS[kind]} on line {span.line} must list columns, then ->, then the columns they determine",
                    span,
                    self._prev.text,
                )
            dependent = self._parse_marker_columns(kind, span)
            if len({name.lower() for name in determinant}) != len(determinant):
                raise UnattachedMarker(
                    f"the {MARKER_NOUNS[kind]} on line {span.line} names the same column more than once",
                    span,
                    self._prev.text,
                )
            return determinant, dependent

        def _parse_marker_domain(self, kind: ColumnMarkerKind, span: Span) -> tuple[tuple[str, ...], tuple[LiteralValue, ...]]:
            """`column IN (literal, ...)`, through the marker's closing parenthesis.

            Members are distinct, non-null string, numeric, and boolean literals.
            """

            def malformed(problem: str) -> UnattachedMarker:
                return UnattachedMarker(f"the {MARKER_NOUNS[kind]} on line {span.line} {problem}", span, self._prev.text)

            column = self._parse_id_var(any_token=False)
            if column is None or not self._match(TokenType.IN) or not self._match(TokenType.L_PAREN):
                raise malformed("must be written as ENUM(column IN ('value', ...))")
            expressions = tuple(self._parse_csv(self._parse_bitwise))
            if not self._match(TokenType.R_PAREN) or not self._match(TokenType.R_PAREN):
                raise malformed("must be written as ENUM(column IN ('value', ...))")
            if not expressions:
                raise malformed("lists no values")
            values: list[LiteralValue] = []
            for expression in expressions:
                if isinstance(expression, exp.Null):
                    raise malformed("lists NULL; NULL is never in an Enumerated Domain, and NOT NULL governs it")
                value = literal_value(expression)
                if value is None:
                    raise malformed(f"lists {expression.sql(dialect=self.dialect)}, which is not a string, numeric, or boolean literal")
                if value in values:
                    raise malformed(f"lists {value.sql()} more than once")
                values.append(value)
            return (self._marker_identifier(column, span),), tuple(values)

        def _parse_marker_reference(self, kind: ColumnMarkerKind, span: Span, count: int) -> tuple[str, tuple[str, ...]]:
            """`REFERENCES relation(col, ...)`, pairing `count` columns by position."""
            missing = UnattachedMarker(
                f"the {MARKER_NOUNS[kind]} on line {span.line} must continue with REFERENCES relation(column, ...)",
                span,
                self._prev.text,
            )
            if not self._match(TokenType.REFERENCES):
                raise missing
            parts = [self._parse_id_var(any_token=False)]
            while parts[-1] is not None and self._match(TokenType.DOT):
                parts.append(self._parse_id_var(any_token=False))
            if None in parts or not self._match(TokenType.L_PAREN):
                raise missing
            names = [self._marker_identifier(part, span) for part in parts if part is not None]
            if any("." in name for name in names):
                raise UnattachedMarker("dots inside quoted relation identifiers are not supported", span, self._prev.text)
            relation = ".".join(names)
            columns = self._parse_marker_columns(kind, span)
            if len(columns) != count:
                raise UnattachedMarker(
                    f"the {MARKER_NOUNS[kind]} on line {span.line} pairs {count} column(s) with {len(columns)} "
                    f"referenced column(s) of {relation}",
                    span,
                    self._prev.text,
                )
            return relation, columns

    return type(
        f"SqlAssert{parent.__name__}",
        (parent,),
        {"Tokenizer": _Tokenizer, "Parser": _Parser},
    )


@dataclass(frozen=True)
class ParsedProgram:
    """One SQL Program. Sequence arguments may be any iterable; what is stored
    is always an immutable tuple."""

    # CREATE and ALTER TABLE statements, in program order.
    create_statements: tuple[Expr, ...] = ()
    root_select: exp.Query | None = None
    diagnostics: tuple[Diagnostic, ...] = ()
    # The SQL text and its tokens, from which Rewrites place their edits.
    sql: str = ""
    tokens: tuple[Token, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "create_statements", tuple(self.create_statements))
        object.__setattr__(self, "diagnostics", tuple(self.diagnostics))
        object.__setattr__(self, "tokens", tuple(self.tokens))


class SqlParser:
    """Parses SQL text of one dialect into a SQL Program."""

    def __init__(self, dialect: str) -> None:
        self.dialect = dialect
        self.dialect_class = sqlassert_dialect(dialect)

    def parse(self, sql: str) -> ParsedProgram:
        # Reported first, and on every path: a mistyped marker is invisible to
        # the grammar, so nothing later in parsing can notice it.
        dialect = self.dialect_class()
        try:
            tokens = dialect.tokenize(sql)
        except SqlglotError as error:
            return ParsedProgram(diagnostics=(*_unrecognized_markers(sql, _marker_shapes(sql)), self._unparseable(sql, error)))
        shapes = _marker_shapes(sql, tokens)
        diagnostics = _unrecognized_markers(sql, shapes)
        try:
            statements = [statement for statement in dialect.parser().parse(tokens, sql) if statement]
        except UnattachedMarker as error:
            return ParsedProgram(diagnostics=(*diagnostics, self._unattached(error)))
        except SqlglotError as error:
            return ParsedProgram(diagnostics=(*diagnostics, self._unparseable(sql, error)))

        creates: list[Expr] = []
        selects: list[exp.Query] = []

        for statement in statements:
            if isinstance(statement, exp.Create) or _is_alter_table(statement):
                creates.append(statement)
            elif isinstance(statement, exp.Query):
                selects.append(statement)
            else:
                diagnostics.append(
                    Diagnostic(
                        diag.UNSUPPORTED_STATEMENT,
                        f"statement is not a create statement or a root select: {statement.sql(dialect=self.dialect)}",
                    )
                )

        # A marker only becomes an assertion if the dialect recognised it, so
        # reconcile what the source contains against what parsing produced.
        diagnostics.extend(_unresolved_markers(sql, statements, shapes))
        diagnostics.extend(
            Diagnostic(
                diag.UNSUPPORTED_NATURAL_JOIN, "NATURAL JOIN is unsupported and an anti-pattern; write an explicit JOIN with ON or USING",
                Origin(SQL, join.sql(dialect=self.dialect), min((node.meta["line"] for node in join.walk() if "line" in node.meta), default=None)),
            )
            for statement in statements for join in statement.find_all(exp.Join) if join.args.get("method") == "NATURAL"
        )

        if len(selects) > 1:
            diagnostics.append(
                Diagnostic(
                    diag.MULTIPLE_ROOT_SELECTS,
                    f"a SQL program allows at most one root select, found {len(selects)}",
                )
            )
            return ParsedProgram(tuple(creates), None, tuple(diagnostics), sql, tuple(tokens))

        return ParsedProgram(tuple(creates), selects[0] if selects else None, tuple(diagnostics), sql, tuple(tokens))

    def _unattached(self, error: UnattachedMarker) -> Diagnostic:
        return Diagnostic(diag.UNATTACHED_MARKER, str(error), Origin.marked(error.text, error.span))

    def _unparseable(self, sql: str, error: SqlglotError) -> Diagnostic:
        """A parse failure, naming a marker when the program contains one.

        A marker somewhere its rule never runs breaks the grammar outright,
        and the reader should not have to hunt for SQL that is not broken.
        """
        marker = self._marker_token(sql)
        if marker is None:
            return Diagnostic(diag.SQL_PARSE_FAILED, f"SQL could not be parsed: {error}")
        span = Span.of(sql, marker.start, marker.end + 1)
        return Diagnostic(
            diag.SQL_PARSE_FAILED,
            f"SQL could not be parsed, and a marker is on line {span.line}: {error}",
            Origin.marked(marker.text, span),
        )

    def _marker_token(self, sql: str) -> Token | None:
        try:
            tokens = self.dialect_class.Tokenizer().tokenize(sql)  # ty: ignore[missing-attribute]
        except SqlglotError:
            return None
        return next(
            (token for token in tokens if token.token_type in _FIXED_MARKER_TOKENS),
            None,
        )


def _is_recognized_marker(text: str) -> bool:
    """Whether `text` (a whole `/**...*/`-shaped span) is a marker this
    dialect's grammar actually tokenizes -- a join marker exactly,
    or a column marker's fixed open literal followed by
    its close, with a variable column list in between that this text-level
    check does not itself validate; the grammar does that once it parses.

    Whitespace runs collapse to one space because the tokenizer matches a
    multi-word literal such as `ASSERT UNIQUE` across any whitespace run.
    """
    upper = re.sub(r"\s+", " ", text.upper())
    if upper in MARKERS:
        return True
    return upper.endswith("**/") and any(upper.startswith(open_) for open_ in _COLUMN_MARKER_OPENS)


def _unrecognized_markers(sql: str, shapes: list[re.Match[str]]) -> list[Diagnostic]:
    """Comments shaped like a marker that are not one.

    `/**…*/` is assertion syntax, so a comment written that way and left
    unrecognized is far likelier a mistyped marker than a note — and a mistyped
    marker that was silently ignored would read to its author as a proof.
    """
    # `MARKERS` also holds the fragment literals a parameterized marker
    # tokenizes as (`"/**ASSERT UNIQUE("`, `"**/"`) -- real grammar, but not
    # themselves complete, user-facing marker shapes, so this list shows only
    # whole shapes: the bare join markers, and each parameterized marker's
    # full open-to-close form.
    recognized = ", ".join(
        sorted(literal for literal, token in MARKERS.items() if token in _FIXED_MARKER_TOKENS)
        + sorted(_marker_shape(open_, kind) for open_, kind in _COLUMN_MARKER_OPENS.items())
    )
    return [
        Diagnostic(
            diag.UNRECOGNIZED_MARKER,
            f"{match.group(0)!r} on line {span.line} is not a sqlassert marker; "
            f"{_marker_hint(match.group(0))}the markers are {recognized}",
            Origin.marked(match.group(0), span),
        )
        for match in shapes
        if not _is_recognized_marker(match.group(0))
        for span in (Span.of(sql, match.start(), match.end()),)
    ]


def _marker_shape(open_: str, kind: ColumnMarkerKind) -> str:
    """The whole user-facing shape of a column marker opening with `open_`."""
    reference = " REFERENCES relation(...)" if kind in FOREIGN_KEY_KINDS else ""
    columns = "... -> ..." if kind in DETERMINES_KINDS else "column IN ('value', ...)" if kind in ENUM_KINDS else "..."
    return f"{open_}{columns}){reference}**/"


def _marker_hint(text: str) -> str:
    """Point a marker written without `ASSERT`, or a `DECLARE` that only an
    Assertion can be, at its explicit spelling."""
    if re.sub(r"\s+", " ", text.upper()) == "/**DECLARE EXHAUSTIVE**/":
        return "exhaustiveness can only be asserted, as in '/**ASSERT EXHAUSTIVE**/', never declared; "
    explicit = "/**ASSERT " + text[3:]
    if _is_recognized_marker(explicit):
        return f"assertions need an explicit ASSERT, as in {explicit!r}; "
    return ""


def _unresolved_markers(sql: str, statements: list[Expr], shapes: list[re.Match[str]]) -> list[Diagnostic]:
    """Recognized markers that did not become assertions.

    Every marker in the source should have reached a join, a Select, or a CASE, or
    raised `UnattachedMarker`. If one merely disappeared, the dialect stopped
    recognising it — and the alternative to reporting that is a program whose
    assertions were never checked reporting as proved.
    """
    written = [match for match in shapes if _is_recognized_marker(match.group(0))]
    resolved = sum(
        1
        for statement in statements
        for join in statement.find_all(exp.Join)
        if assertion_span(join) is not None
    ) + sum(
        len(select.meta.get(_COLUMN_MARKERS_AT, ()))
        for statement in statements
        for select in statement.find_all(exp.Select, exp.SetOperation)
    ) + sum(
        1
        for statement in statements
        for case in statement.find_all(exp.Case)
        if exhaustive_span(case) is not None
    )
    if len(written) <= resolved:
        return []

    first = written[resolved]
    span = Span.of(sql, first.start(), first.end())
    return [
        Diagnostic(
            diag.UNRECOGNIZED_MARKER,
            f"the marker on line {span.line} was not recognized: "
            f"{resolved} of {len(written)} markers became assertions",
            Origin.marked(first.group(0), span),
        )
    ]


def assertion_span(join: exp.Join) -> Span | None:
    """Where the marker asserting a Property of this join is written, if any."""
    return join.meta.get(_ASSERTED_AT)


def join_marker_kind(join: exp.Join) -> JoinMarkerKind | None:
    """The kind (a value of `JOIN_MARKER_KINDS`) of the marker on this join, if any."""
    return join.meta.get(_JOIN_MARKER_KIND)


def join_origin(join: exp.Join, dialect: str) -> Origin:
    """A readable origin for an asserted join: its marker's span."""
    span = assertion_span(join)
    assert span is not None, "only an asserted join has a join origin"
    return Origin.marked(join.sql(dialect=dialect), span)


def exhaustive_span(case: exp.Case) -> Span | None:
    """Where the marker asserting this CASE exhaustive is written, if any."""
    return case.meta.get(_EXHAUSTIVE_AT)


def _is_alter_table(statement: Expr) -> bool:
    return isinstance(statement, exp.Alter) and (statement.args.get("kind") or "").upper() == "TABLE"


def _spanned_modifier(parse):
    return lambda self: self._spanned(parse)


def _hoist_from_first_joins(query: Expr | None) -> None:
    """A DuckDB FROM-first Select (`FROM a JOIN b ... SELECT ...`, or a bare
    `FROM a JOIN b`): SQLGlot hangs its joins on its first source, a table
    or derived table, where a Select written SELECT-first holds them itself
    (a parenthesized join's own stay inside it, on its first source). They
    move to the Select, so both read alike. It is the leftmost operand of a
    set operation."""
    while isinstance(query, exp.SetOperation):
        query = query.this
    from_ = query.args.get("from_") if isinstance(query, exp.Select) else None
    source = from_.this if isinstance(from_, exp.From) else None
    if isinstance(source, Expr) and source.args.get("joins") and isinstance(query, exp.Select):
        joins = source.args["joins"]
        source.set("joins", None)
        query.set("joins", [*joins, *(query.args.get("joins") or ())])


def span(node: Expr) -> tuple[int, int] | None:
    """The `(start, end)` source offsets where a Join, query clause, function
    call or plain DISTINCT is written; for a Select, `(start, start)`: where
    it starts."""
    return node.meta.get(_SPAN)


def written_at(node: Expr) -> Span | None:
    """Where `node` is written: a Join from its first keyword to its last
    token; any other node from its first identifier or literal to its last,
    the positions SQLGlot keeps (keywords and parentheses around them are left
    out). None when it carries no position."""
    if (at := node.meta.get(_WRITTEN_AT)) is not None:
        return at
    tokens = [descendant.meta for descendant in node.walk() if "start" in descendant.meta and "col" in descendant.meta]
    if not tokens:
        return None
    first = min(tokens, key=lambda meta: meta["start"])
    last = max(tokens, key=lambda meta: meta["end"])
    # SQLGlot's `col` is the column of a token's last character.
    return Span(first["line"], first["col"] - (first["end"] - first["start"]), last["line"], last["col"] + 1)


def column_markers(query: exp.Query) -> tuple[ColumnMarker, ...]:
    """Every column marker written on `query` -- a Select, or a set operation
    when written after its last token. Those whose kind is in
    `DECLARED_KINDS` are Property Declarations, the rest Assertions."""
    return tuple(query.meta.get(_COLUMN_MARKERS_AT, ()))


def grouping(select: exp.Select) -> list[Expr] | None:
    """What `select` groups by, or None when it does not aggregate.

    [] is one group: a scalar aggregate (an aggregate function outside any
    window, with no GROUP BY) or `GROUP BY ()`. The empty grouping set groups
    by nothing, so `GROUP BY (), a` is `GROUP BY a`. GROUPING SETS, ROLLUP and
    CUBE are not in the list: the caller checks the Group for them. An
    aggregate under QUALIFY is None: QUALIFY lowers it. `GROUP BY ALL` groups
    by the select items that contain no aggregate or window.
    """
    group = select.args.get("group")
    if isinstance(group, exp.Group) and group.args.get("all"):
        return [
            item.this if isinstance(item, exp.Alias) else item for item in select.expressions
            if item.find(exp.AggFunc, exp.Window) is None
        ]
    if isinstance(group, exp.Group):
        return [expression for expression in group.expressions if not (isinstance(expression, exp.Tuple) and not expression.expressions)]
    if select.args.get("qualify") is None and any(
        isinstance(node, exp.AggFunc) and node.find_ancestor(exp.Window, exp.Select) is select
        for item in select.expressions for node in item.find_all(exp.AggFunc)
    ):
        return []
    return None


def marker_position(node: exp.Join | exp.Query | exp.Case) -> tuple[int, int] | None:
    """The source `(offset, line)` where a marker for this Join, Select, or
    simple CASE would be written, or None for a join no marker can precede,
    such as a comma join, and for a searched CASE."""
    return node.meta.get(_MARKER_POSITION)
