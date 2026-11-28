"""Same schema, same answer, whether it comes from SQL or the catalog (ADR 0005).

Each case is a schema of one or two tables and queries over it. The schema is
declared four ways: all of it in the SQL, all of it in a live DuckDB catalog,
and split either way: the referenced table in the catalog and the referencing
one in the SQL, or the referencing table in the catalog and the referenced one
in the SQL (a catalog foreign key binds to the table the SQL declares under
its target's name). Every way gives every assertion the same outcome.
"""

from __future__ import annotations

from dataclasses import dataclass

import pytest

from sqlassert import Outcome, Report, analyze
from sqlassert.main import analyze_database

duckdb = pytest.importorskip("duckdb")

from sqlassert.discovery.duckdb import DuckDBKnowledgeFetcher  # noqa: E402

USERS = "CREATE TABLE users (id INTEGER PRIMARY KEY, email VARCHAR);"
MEMBERSHIPS = "CREATE TABLE memberships (org_id INTEGER, user_id INTEGER, PRIMARY KEY (org_id, user_id));"
JOINED = "SELECT * FROM orders /**ASSERT EXACTLY ONE**/ JOIN users ON orders.user_id = users.id"
COVERED = "SELECT user_id FROM orders /**ASSERT FOREIGN KEY(user_id) REFERENCES users(id)**/"


@dataclass(frozen=True)
class Case:
    # The table others reference (or the only one), then the one that references it.
    referenced: str
    referencing: str
    queries: tuple[str, ...]


CASES = {
    "column-less inline REFERENCES": Case(
        USERS, "CREATE TABLE orders (id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users);", (JOINED, COVERED),
    ),
    "column-less FOREIGN KEY constraint": Case(
        USERS, "CREATE TABLE orders (id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL, FOREIGN KEY (user_id) REFERENCES users);",
        (JOINED, COVERED),
    ),
    "column-less REFERENCES onto a composite primary key": Case(
        MEMBERSHIPS,
        "CREATE TABLE seats (org INTEGER NOT NULL, member INTEGER NOT NULL, FOREIGN KEY (org, member) REFERENCES memberships);",
        ("SELECT * FROM seats /**ASSERT EXACTLY ONE**/ JOIN memberships "
         "ON seats.org = memberships.org_id AND seats.member = memberships.user_id",),
    ),
    "explicit-column REFERENCES": Case(
        USERS, "CREATE TABLE orders (id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id));", (JOINED, COVERED),
    ),
    "primary key": Case(
        "CREATE TABLE users (id INTEGER PRIMARY KEY, email VARCHAR NOT NULL);",
        "CREATE TABLE orders (id INTEGER PRIMARY KEY, user_id INTEGER);",
        ("SELECT id, email FROM users /**ASSERT PRIMARY KEY(id)**/",
         "SELECT * FROM orders /**ASSERT MANY TO ONE**/ JOIN users ON orders.user_id = users.id",
         # Grouped by its primary key, a table's other columns are determined.
         "SELECT users.email FROM users GROUP BY users.id /**ASSERT NOT NULL(email)**/"),
    ),
    "UNIQUE constraint": Case(
        "CREATE TABLE accounts (id INTEGER, handle VARCHAR UNIQUE, PRIMARY KEY (id));",
        "CREATE TABLE logins (account VARCHAR);",
        ("SELECT handle FROM accounts /**ASSERT UNIQUE(handle)**/",
         "SELECT * FROM logins /**ASSERT MANY TO ONE**/ JOIN accounts ON logins.account = accounts.handle"),
    ),
    "UNIQUE INDEX": Case(
        "CREATE TABLE accounts (id INTEGER PRIMARY KEY, handle VARCHAR); CREATE UNIQUE INDEX accounts_handle ON accounts (handle);",
        "CREATE TABLE logins (account VARCHAR);",
        ("SELECT handle FROM accounts /**ASSERT UNIQUE(handle)**/",
         "SELECT * FROM logins /**ASSERT MANY TO ONE**/ JOIN accounts ON logins.account = accounts.handle"),
    ),
    "NOT NULL": Case(
        "CREATE TABLE accounts (id INTEGER, handle VARCHAR NOT NULL);",
        "CREATE TABLE logins (account VARCHAR);",
        ("SELECT handle FROM accounts /**ASSERT NOT NULL(handle)**/",
         "SELECT accounts.handle FROM logins JOIN accounts ON logins.account = accounts.handle /**ASSERT NOT NULL(handle)**/"),
    ),
    "CHECK constraints": Case(
        "CREATE TABLE accounts (id INTEGER PRIMARY KEY, status VARCHAR CHECK (status IN ('new', 'paid')), kind VARCHAR, "
        "tier INTEGER, CONSTRAINT k CHECK (kind = 'a' AND tier IN (1, 2)));",
        "CREATE TABLE logins (account INTEGER);",
        ("SELECT status FROM accounts /**ASSERT ENUM(status IN ('new', 'paid'))**/",
         "SELECT kind, tier FROM accounts /**ASSERT ENUM(kind IN ('a'))**/ /**ASSERT ENUM(tier IN (1, 2))**/",
         "SELECT accounts.status FROM logins JOIN accounts ON logins.account = accounts.id "
         "/**ASSERT ENUM(status IN ('new', 'paid'))**/"),
    ),
}


def report(in_sql: tuple[str, ...], in_catalog: tuple[str, ...], query: str) -> Report:
    if not in_catalog:
        return analyze("\n".join(in_sql) + "\n" + query)
    connection = duckdb.connect()
    try:
        for statement in in_catalog:
            connection.execute(statement)
        return analyze_database("\n".join(in_sql) + "\n" + query, DuckDBKnowledgeFetcher(connection))
    finally:
        connection.close()


def outcomes(case: Case, in_sql: tuple[str, ...], in_catalog: tuple[str, ...], query: str) -> list[Outcome]:
    return [assertion.outcome for assertion in report(in_sql, in_catalog, query).assertions]


@pytest.mark.parametrize("name", CASES)
def test_the_same_schema_gives_the_same_outcomes_from_sql_or_the_catalog(name):
    case = CASES[name]
    schema = (case.referenced, case.referencing)
    for query in case.queries:
        declared = outcomes(case, schema, (), query)
        assert declared and set(declared) == {Outcome.PROVED}, query

        assert outcomes(case, (), schema, query) == declared, f"all in the catalog: {query}"
        assert outcomes(case, (case.referencing,), (case.referenced,), query) == declared, f"referenced table in the catalog: {query}"
        # The catalog needs the referenced table for its foreign key; the SQL's declaration of it wins.
        assert outcomes(case, (case.referenced,), schema, query) == declared, f"referencing table in the catalog: {query}"


CATALOG_SCHEMA = (USERS, "CREATE TABLE orders (id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id));")


def test_a_catalog_foreign_key_onto_a_sql_declaration_without_its_columns_warns():
    query = "SELECT * FROM orders /**ASSERT EXACTLY ONE**/ JOIN users ON orders.user_id = users.uid"
    result = report(("CREATE TABLE users (uid INTEGER PRIMARY KEY, email VARCHAR);",), CATALOG_SCHEMA, query)

    assert [assertion.outcome for assertion in result.assertions] == [Outcome.UNKNOWN]
    assert [(warning.code, warning.message) for warning in result.warnings] == [(
        "unbound-foreign-key",
        "the foreign key ('user_id') of memory.main.orders references memory.main.users ('id'), "
        "but the SQL declares users without the column 'id': it is not bound",
    )]


def test_a_catalog_foreign_key_onto_two_sql_declarations_of_its_target_warns():
    query = JOINED.replace("users", "main.users")
    result = report(
        ("CREATE TABLE users (id INTEGER PRIMARY KEY);", "CREATE TABLE main.users (id INTEGER PRIMARY KEY);"),
        CATALOG_SCHEMA, query,
    )

    assert [assertion.outcome for assertion in result.assertions] == [Outcome.UNKNOWN]
    assert [(warning.code, warning.message) for warning in result.warnings] == [(
        "unbound-foreign-key",
        "the foreign key ('user_id') of memory.main.orders references memory.main.users, "
        "which the SQL declares more than once (users, main.users): it is not bound; declare it once",
    )]
