import pytest
import sqlglot
from sqlglot import exp
from sqlglot.dialects.dialect import Dialect
from sqlglot.tokens import TokenType

from sqlassert.ir import LiteralValue
from sqlassert.sql_parse import (
    ColumnMarker,
    ParsedProgram,
    SqlParser,
    SqlassertToken,
    _marker_shapes, _unresolved_markers,
    sqlassert_dialect,
    column_markers,
    exhaustive_span,
    marker_position,
)
from sqlassert.provenance import Span


def at(sql: str, marker: str) -> Span:
    """Where the first `marker` is written in `sql`."""
    start = sql.index(marker)
    return Span.of(sql, start, start + len(marker))


def test_parsed_program_coercion():
    stmt = sqlglot.parse_one("CREATE TABLE t (id INT)")
    query = sqlglot.parse_one("SELECT * FROM t")

    # Pass lists (enumerables) instead of tuples: ParsedProgram's own
    # constructor accepts any iterable even though its fields are typed as
    # tuples, since that's what every field actually stores.
    program = ParsedProgram(
        create_statements=[stmt],  # ty: ignore[invalid-argument-type]
        root_select=query,  # ty: ignore[invalid-argument-type]
        diagnostics=[],  # ty: ignore[invalid-argument-type]
    )

    assert isinstance(program.create_statements, tuple)
    assert program.create_statements == (stmt,)
    assert isinstance(program.diagnostics, tuple)
    assert program.diagnostics == ()


# Adding a token to a dialect is only safe while it stays invisible to every
# other rule. These guard that, since a silent collision would change how
# ordinary SQL parses.

ORDINARY_SQL = [
    "CREATE TABLE t (id INT UNIQUE, x INT)",
    "CREATE TABLE t (a INT, b INT, UNIQUE (a, b))",
    "CREATE TABLE u (id INT PRIMARY KEY, name VARCHAR)",
    "SELECT unique_id FROM t AS unique_t",
    'SELECT * FROM t AS "unique"',
    "SELECT * FROM a JOIN b ON a.x = b.x",
    "SELECT * FROM a LEFT JOIN b ON a.x = b.x",
    "WITH c AS (SELECT 1 AS id) SELECT * FROM c",
    "SELECT 2 ** 3 FROM t",
    "SELECT 2 ** 3 / 1 FROM t",
    "SELECT POWER(x, 2) FROM t",
    "SELECT * FROM t WHERE (a + b) / 2 > 1",
]


@pytest.mark.parametrize("sql", ORDINARY_SQL)
def test_the_marker_dialect_parses_ordinary_sql_exactly_as_its_base_does(sql: str):
    base = [statement.sql(dialect="duckdb") for statement in sqlglot.parse(sql, read="duckdb") if statement]
    ours = [
        statement.sql(dialect="duckdb")
        for statement in sqlglot.parse(sql, read=sqlassert_dialect("duckdb"))
        if statement
    ]

    assert ours == base


@pytest.mark.parametrize("dialect", ["oracle", "redshift"])
def test_the_marker_leaves_legacy_outer_join_syntax_alone(dialect: str):
    """`(+)` is SQLGlot's own JOIN_MARKER token, which ours must not collide with."""
    sql = "SELECT * FROM a, b WHERE a.x = b.x(+)"

    ours = sqlglot.parse_one(sql, read=sqlassert_dialect(dialect)).sql(dialect=dialect)

    assert ours == sqlglot.parse_one(sql, read=dialect).sql(dialect=dialect)


def test_the_marker_token_can_equal_nothing_but_itself():
    """A plain Enum, never an IntEnum: SQLGlot's TokenType is an IntEnum, so a
    member of ours sharing an integer value would be swallowed by its keyword
    sets."""
    marker = SqlassertToken.SQLASSERT_JOIN_MARKER
    parser = Dialect.get_or_raise("duckdb").parser_class

    assert not any(marker == token_type for token_type in TokenType)
    assert marker not in parser.ID_VAR_TOKENS
    assert marker not in parser.TABLE_ALIAS_TOKENS


def test_one_dialect_class_is_built_per_base_dialect():
    """SQLGlot registers dialect classes by name, so they must be cached."""
    assert sqlassert_dialect("duckdb") is sqlassert_dialect("duckdb")
    assert sqlassert_dialect("duckdb") is not sqlassert_dialect("postgres")


def test_parsing_registers_no_dialect_beyond_the_one_it_needs():
    """The parser resolves its dialect once and reuses it.

    Passing the resolved class back into the factory builds a second, doubly
    wrapped dialect and defeats the cache.
    """
    before = set(Dialect.classes)
    parser = SqlParser("duckdb")

    parser.parse("SELECT * FROM a /**ASSERT MANY TO ONE**/ JOIN b ON a.x = b.x")
    parser.parse("SELEC * FROM")  # the failure path re-tokenizes

    assert set(Dialect.classes) - before <= {"sqlassertduckdb"}


def test_a_marker_the_dialect_did_not_recognize_is_reported():
    """The safety net for the SQLGlot coupling in `sqlassert_dialect`.

    Parsing with the plain base dialect is what the world looks like if that
    coupling breaks at the tokenizer: the marker stays an ordinary comment and
    quietly becomes nothing. Reached directly because the public seam cannot
    produce it without breaking SQLGlot — and without this guard the program
    would report as proved.
    """
    sql = "CREATE TABLE u (id INTEGER PRIMARY KEY);\nSELECT * FROM s /**ASSERT MANY TO ONE**/ JOIN u ON s.id = u.id"
    unrecognized = [statement for statement in sqlglot.parse(sql, read="duckdb") if statement]

    diagnostics = _unresolved_markers(sql, unrecognized, _marker_shapes(sql))

    assert [diagnostic.code for diagnostic in diagnostics] == ["unrecognized-marker"]
    origin = diagnostics[0].origin
    assert origin is not None
    assert origin.line == 2


def test_recognized_markers_leave_the_reconciliation_quiet():
    sql = "CREATE TABLE u (id INTEGER PRIMARY KEY);\nSELECT * FROM s /**ASSERT MANY TO ONE**/ JOIN u ON s.id = u.id"
    parser = SqlParser("duckdb")
    statements = [statement for statement in sqlglot.parse(sql, read=parser.dialect_class) if statement]

    assert _unresolved_markers(sql, statements, _marker_shapes(sql)) == []


# Unique Set Assertion markers -- `/**ASSERT UNIQUE(...)**/` and
# `/**ASSERT KEY(...)**/` -- attach at the one production shared by a Root
# Select, a CTE, a view body, and a subquery, trailing right before whatever
# closes that Select Expression.

UNIQUE_SET_ATTACHMENT_SITES = [
    ("root select", "SELECT id FROM t /**ASSERT UNIQUE(id)**/", 1),
    ("view body", "CREATE VIEW v AS SELECT id FROM t /**ASSERT UNIQUE(id)**/", 1),
    ("cte body", "WITH c AS (SELECT id FROM t /**ASSERT UNIQUE(id)**/) SELECT * FROM c", 1),
    ("subquery body", "SELECT * FROM (SELECT id FROM t /**ASSERT UNIQUE(id)**/) AS s", 1),
]


@pytest.mark.parametrize(("label", "sql", "expected_count"), UNIQUE_SET_ATTACHMENT_SITES)
def test_a_unique_set_assertion_marker_attaches_at_every_select_expression_site(
    label: str, sql: str, expected_count: int
):
    parser = SqlParser("duckdb")
    program = parser.parse(sql)

    assert program.diagnostics == (), label
    statements = (*program.create_statements, program.root_select)
    found = [
        markers
        for statement in statements
        if statement is not None
        for select in statement.find_all(exp.Select)
        for markers in [column_markers(select)]
        if markers
    ]
    assert len(found) == expected_count, label
    assert found[0] == (ColumnMarker("unique", ("id",), at(sql, "/**ASSERT UNIQUE(id)**/")),), label


def test_a_key_marker_is_recognized():
    parser = SqlParser("duckdb")
    sql = "SELECT id FROM t /**ASSERT KEY(id)**/"
    program = parser.parse(sql)

    assert program.diagnostics == ()
    assert program.root_select is not None
    markers = column_markers(program.root_select)
    assert markers == (ColumnMarker("key", ("id",), Span(1, 18, 1, 38)),)


def test_stacked_unique_set_assertion_markers_are_all_recognized():
    parser = SqlParser("duckdb")
    sql = "SELECT a, b FROM t /**ASSERT UNIQUE(a)**/ /**ASSERT KEY(a, b)**/"
    program = parser.parse(sql)

    assert program.diagnostics == ()
    assert program.root_select is not None
    markers = column_markers(program.root_select)
    assert markers == (
        ColumnMarker("unique", ("a",), at(sql, "/**ASSERT UNIQUE(a)**/")),
        ColumnMarker("key", ("a", "b"), at(sql, "/**ASSERT KEY(a, b)**/")),
    )


UNIQUE_SET_MARKER_SHAPES = [
    "/**ASSERT UNIQUE(id)**/",
    "/**ASSERT UNIQUE(id, name)**/",
    "/**ASSERT KEY(id)**/",
    "/**ASSERT KEY(id, name)**/",
]


@pytest.mark.parametrize("marker", UNIQUE_SET_MARKER_SHAPES)
def test_a_unique_set_assertion_marker_does_not_disturb_ordinary_sql_around_it(marker: str):
    sql = f"SELECT id, name FROM t {marker}"
    base = sqlglot.parse_one("SELECT id, name FROM t", read="duckdb").sql(dialect="duckdb")

    parser = SqlParser("duckdb")
    program = parser.parse(sql)

    assert program.diagnostics == ()
    assert program.root_select is not None
    assert program.root_select.sql(dialect="duckdb") == base


def test_a_declaration_marker_is_recognized_as_declared():
    parser = SqlParser("duckdb")
    sql = "SELECT a, b FROM t /**DECLARE UNIQUE(a)**/ /**ASSERT UNIQUE(a, b)**/"
    program = parser.parse(sql)

    assert program.diagnostics == ()
    assert program.root_select is not None
    markers = column_markers(program.root_select)
    assert markers == (
        ColumnMarker("unique", ("a",), at(sql, "/**DECLARE UNIQUE(a)**/"), declared=True),
        ColumnMarker("unique", ("a", "b"), at(sql, "/**ASSERT UNIQUE(a, b)**/")),
    )


def test_every_join_and_select_records_where_its_marker_would_be_written():
    sql = "SELECT a FROM t UNION SELECT a FROM (SELECT a FROM u) AS s LEFT JOIN v USING (a), w"
    root = SqlParser("duckdb").parse(sql).root_select
    assert root is not None

    ends = sorted(sql[: position[0]] for select in root.find_all(exp.Select) if (position := marker_position(select)))
    starts = {marker_position(join) for join in root.find_all(exp.Join)}

    assert ends == ["SELECT a FROM t", "SELECT a FROM t UNION SELECT a FROM (SELECT a FROM u", sql]
    # A comma join has no JOIN keyword for a marker to precede.
    assert starts == {(sql.index("LEFT JOIN"), 1), None}


def test_a_foreign_key_marker_records_its_referenced_relation_and_columns():
    parser = SqlParser("duckdb")
    asserted = "/**ASSERT FOREIGN KEY(a, b) REFERENCES app.u(x, y)**/"
    declared = "/**DECLARE FOREIGN KEY(a) REFERENCES u(x)**/"
    sql = f"SELECT a, b FROM t {asserted} {declared}"
    program = parser.parse(sql)

    assert program.diagnostics == ()
    assert program.root_select is not None
    markers = column_markers(program.root_select)
    assert markers == (
        ColumnMarker("foreign-key", ("a", "b"), at(sql, asserted), False, "app.u", ("x", "y")),
        ColumnMarker("foreign-key", ("a",), at(sql, declared), True, "u", ("x",)),
    )


def test_a_foreign_key_marker_does_not_disturb_ordinary_sql_around_it():
    base = sqlglot.parse_one("SELECT a FROM t UNION SELECT b FROM s", read="duckdb").sql(dialect="duckdb")

    program = SqlParser("duckdb").parse("SELECT a FROM t /**ASSERT FOREIGN KEY(a) REFERENCES u(x)**/ UNION SELECT b FROM s")

    assert program.diagnostics == ()
    assert program.root_select is not None
    assert program.root_select.sql(dialect="duckdb") == base


def test_an_unrecognized_marker_lists_the_foreign_key_shape():
    program = SqlParser("duckdb").parse("SELECT a FROM t /**ASSERT FOREIGN(a)**/")

    assert [d.code for d in program.diagnostics] == ["unrecognized-marker"]
    assert "/**ASSERT FOREIGN KEY(...) REFERENCES relation(...)**/" in program.diagnostics[0].message


def test_an_enum_marker_records_its_column_and_typed_literals():
    program = SqlParser("duckdb").parse("SELECT a FROM t /**ASSERT ENUM(a IN ('x', 1, -2.50, 1e3, TRUE))**/ /**DECLARE ENUM(a IN (+007))**/")

    assert program.diagnostics == ()
    assert program.root_select is not None
    markers = column_markers(program.root_select)
    assert [(m.kind, m.declared, m.columns, m.values) for m in markers] == [
        (
            "enum",
            False,
            ("a",),
            (
                LiteralValue(type="string", text="x"),
                LiteralValue(type="numeric", text="1"),
                LiteralValue(type="numeric", text="-2.50"),
                LiteralValue(type="numeric", text="1e3"),
                LiteralValue(type="boolean", text="TRUE"),
            ),
        ),
        ("enum", True, ("a",), (LiteralValue(type="numeric", text="7"),)),
    ]


def test_an_unrecognized_marker_lists_the_enum_shape():
    program = SqlParser("duckdb").parse("SELECT a FROM t /**ASSERT ENUMS(a)**/")

    assert "/**ASSERT ENUM(column IN ('value', ...))**/" in program.diagnostics[0].message


@pytest.mark.parametrize(
    "plain",
    [
        "SELECT CASE s WHEN 'a' THEN 1 END AS n FROM t",
        "SELECT CASE s WHEN 'a' THEN 1 ELSE 2 END + 1 AS n FROM t WHERE x = 1",
        "SELECT * FROM t WHERE CASE s WHEN 1 THEN TRUE END",
        "SELECT coalesce(CASE s WHEN TRUE THEN 'y' END, 'n') FROM t",
    ],
)
def test_a_case_marker_records_its_span_and_leaves_the_case_alone(plain: str):
    sql = plain.replace("CASE", "\n/**ASSERT EXHAUSTIVE**/ CASE", 1)
    base = sqlglot.parse_one(plain, read="duckdb").sql(dialect="duckdb")

    program = SqlParser("duckdb").parse(sql)

    assert program.diagnostics == ()
    assert program.root_select is not None
    assert program.root_select.sql(dialect="duckdb") == base
    case, = program.root_select.find_all(exp.Case)
    assert exhaustive_span(case) == Span(2, 1, 2, 24)


def test_an_unrecognized_marker_lists_the_case_marker():
    diagnostic, = SqlParser("duckdb").parse("SELECT /**ASSERT EXHAUSTIV**/ 1").diagnostics
    assert "/**ASSERT EXHAUSTIVE**/" in diagnostic.message


@pytest.mark.parametrize("sql", [
    "SELECT a FROM t /**ASSERT NOT NULL()**/",
    "SELECT a FROM t /**ASSERT UNIQUE(a, a)**/",
    "SELECT a FROM t /**ASSERT ENUM(a IN ('x', 'x'))**/",
    "SELECT a FROM t /**ASSERT FOREIGN KEY(a) REFERENCES s(x, y)**/",
    "SELECT a FROM t /**ASSERT DETERMINES(a b)**/",
])
def test_a_malformed_column_marker_is_reported_as_written(sql: str):
    """The Origin names the marker, not whichever token parsing stopped at."""
    (diagnostic,) = SqlParser("duckdb").parse(sql).diagnostics
    open_ = sql[sql.index("/**"):sql.index("(") + 1]

    assert diagnostic.code == "unattached-marker"
    assert diagnostic.origin is not None and diagnostic.origin.detail == open_
    assert diagnostic.origin.span == at(sql, open_)
