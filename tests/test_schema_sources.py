"""Same schema, same answer, whether it comes from SQL or the catalog (ADR 0005).

Each case is a schema of one or two tables and queries over it. The schema is
declared three ways: all of it in the SQL, all of it in a live DuckDB catalog,
and split, the referenced table in the catalog and the referencing one in the
SQL. Every way gives every assertion the same outcome.
"""

from __future__ import annotations

from dataclasses import dataclass

import pytest

from sqlassert import Outcome, analyze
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
    "NOT NULL": Case(
        "CREATE TABLE accounts (id INTEGER, handle VARCHAR NOT NULL);",
        "CREATE TABLE logins (account VARCHAR);",
        ("SELECT handle FROM accounts /**ASSERT NOT NULL(handle)**/",
         "SELECT accounts.handle FROM logins JOIN accounts ON logins.account = accounts.handle /**ASSERT NOT NULL(handle)**/"),
    ),
}


def outcomes(case: Case, in_sql: tuple[str, ...], in_catalog: tuple[str, ...], query: str) -> list[Outcome]:
    if not in_catalog:
        return [assertion.outcome for assertion in analyze("\n".join(in_sql) + "\n" + query).assertions]
    connection = duckdb.connect()
    try:
        for statement in in_catalog:
            connection.execute(statement)
        report = analyze_database("\n".join(in_sql) + "\n" + query, DuckDBKnowledgeFetcher(connection))
    finally:
        connection.close()
    return [assertion.outcome for assertion in report.assertions]


@pytest.mark.parametrize("name", CASES)
def test_the_same_schema_gives_the_same_outcomes_from_sql_or_the_catalog(name):
    case = CASES[name]
    schema = (case.referenced, case.referencing)
    for query in case.queries:
        declared = outcomes(case, schema, (), query)
        assert declared and set(declared) == {Outcome.PROVED}, query

        assert outcomes(case, (), schema, query) == declared, f"all in the catalog: {query}"
        assert outcomes(case, (case.referencing,), (case.referenced,), query) == declared, f"referenced table in the catalog: {query}"
