"""Why a Unique Set assertion is UNKNOWN: its Causes (`rules/causes`)
and how `sqlassert check` shows them, causes first."""

from __future__ import annotations

import json

import pytest

from sqlassert import analyze
from sqlassert.__main__ import main
from sqlassert.reporting import Step

# Issue 75's case: account and card transactions joined to lookups, combined
# by a UNION ALL that `is_card` separates, then labelled.
TRANSACTIONS = """CREATE TABLE account_transactions (
    transaction_id VARCHAR, account_id VARCHAR, user_id VARCHAR NOT NULL,
    description VARCHAR, amount DECIMAL(18, 2), counterparty VARCHAR,
    UNIQUE (transaction_id, account_id, user_id)
);
CREATE TABLE accounts (
    account_id VARCHAR, organisation_id VARCHAR, user_id VARCHAR NOT NULL,
    UNIQUE (account_id, organisation_id, user_id)
);
CREATE TABLE card_transactions (
    transaction_id VARCHAR, card_account_id VARCHAR, user_id VARCHAR,
    description VARCHAR, amount DECIMAL(18, 2),
    UNIQUE (transaction_id, card_account_id, user_id)
);
CREATE TABLE cards (
    card_account_id VARCHAR, user_id VARCHAR NOT NULL, organisation_id VARCHAR,
    UNIQUE (card_account_id, user_id)
);
CREATE TABLE banks (organisation_id VARCHAR NOT NULL UNIQUE, bank_name VARCHAR NOT NULL);
CREATE TABLE flagged_counterparties (tax_id VARCHAR);
CREATE TABLE transaction_category (
    transaction_id VARCHAR, account_id VARCHAR, is_card BOOLEAN, category_id VARCHAR,
    UNIQUE (transaction_id, account_id, is_card)
);
CREATE TABLE users (user_id VARCHAR PRIMARY KEY, user_type VARCHAR);
CREATE TABLE users_in_scope (user_id VARCHAR PRIMARY KEY);

WITH account_rows AS (
    SELECT
        t.transaction_id, t.account_id, a.user_id, t.description, t.amount,
        FALSE AS is_card, b.bank_name, f.tax_id AS flagged_tax_id
    FROM account_transactions AS t
    LEFT JOIN accounts AS a USING (account_id)
    LEFT JOIN banks AS b USING (organisation_id)
    LEFT JOIN (SELECT DISTINCT tax_id FROM flagged_counterparties) AS f
        ON lpad(regexp_replace(t.counterparty, '[^0-9]', '', 'g'), 14, '0') = f.tax_id
    WHERE t.user_id IN (SELECT user_id FROM users_in_scope)
),
card_rows AS (
    SELECT
        t.transaction_id, t.card_account_id AS account_id, t.user_id, t.description, t.amount,
        TRUE AS is_card, b.bank_name, NULL::VARCHAR AS flagged_tax_id
    FROM card_transactions AS t
    LEFT JOIN cards AS c USING (card_account_id, user_id)
    LEFT JOIN banks AS b USING (organisation_id)
    WHERE t.user_id IN (SELECT user_id FROM users_in_scope)
),
all_rows AS (
    SELECT * FROM account_rows
    UNION ALL BY NAME
    SELECT * FROM card_rows
),
labelled AS (
    SELECT t.*, tc.category_id, coalesce(u.user_type, '?') AS user_type
    FROM all_rows AS t
    LEFT JOIN transaction_category AS tc USING (transaction_id, account_id, is_card)
    LEFT JOIN users AS u ON t.user_id = u.user_id
)
SELECT transaction_id, account_id, is_card, user_id, description, amount, bank_name, category_id, user_type
FROM labelled
/**ASSERT UNIQUE(transaction_id, account_id, is_card, user_id)**/;
"""

# The account join matched on the user too, `t.user_id` selected.
JOINED_ON_USER = (
    TRANSACTIONS
    .replace("LEFT JOIN accounts AS a USING (account_id)", "LEFT JOIN accounts AS a ON t.account_id = a.account_id AND t.user_id = a.user_id")
    .replace("t.transaction_id, t.account_id, a.user_id,", "t.transaction_id, t.account_id, t.user_id,")
    .replace("LEFT JOIN banks AS b USING (organisation_id)\n    LEFT JOIN (SELECT", "LEFT JOIN banks AS b ON a.organisation_id = b.organisation_id\n    LEFT JOIN (SELECT", 1)
)
# ... and the key that join needs declared.
KEYED = JOINED_ON_USER.replace("UNIQUE (account_id, organisation_id, user_id)", "UNIQUE (account_id, organisation_id, user_id), UNIQUE (account_id, user_id)")


def causes(sql: str) -> list[tuple[int | None, str | None, str | None, str]]:
    """Each Cause of the one assertion: its line, tag, code and text."""
    assertion, = analyze(sql, dialect="duckdb").assertions
    explanation = assertion.explanation
    if explanation is None:
        return []
    return [(cause.origin.line if cause.origin else None, cause.tag, cause.code, cause.text) for cause in explanation.causes()]


def details(sql: str) -> list[str]:
    assertion, = analyze(sql, dialect="duckdb").assertions
    assert assertion.explanation is not None
    return [detail for cause in assertion.explanation.causes() for detail in cause.details]


def test_the_explanation_names_the_join_that_repeats_rows_and_the_key_the_select_drops():
    assert causes(TRANSACTIONS) == [
        (32, "sql", "missing-key-columns", "account_transactions AS t: (transaction_id, account_id) is not a key"),
        (33, "sql", "no-unique-set (partial-key)", "LEFT JOIN accounts AS a USING (account_id) is not many-to-one"),
    ]
    assert details(TRANSACTIONS) == [
        "closest minimal key (transaction_id, account_id, user_id), missing user_id",
        "accounts AS a: (account_id, user_id) is not a key",
        "closest minimal key (account_id, organisation_id, user_id), missing organisation_id",
    ]


def test_after_the_join_matches_the_user_only_the_undeclared_key_remains():
    assert causes(JOINED_ON_USER) == [
        (33, "sql", "no-unique-set (partial-key)",
         "LEFT JOIN accounts AS a ON t.account_id = a.account_id AND t.user_id = a.user_id is not many-to-one"),
    ]
    assert details(JOINED_ON_USER)[-1] == "closest minimal key (account_id, organisation_id, user_id), missing organisation_id"


def test_with_the_key_declared_the_assertion_proves():
    assertion, = analyze(KEYED, dialect="duckdb").assertions
    assert assertion.explanation is None and assertion.evidence is not None and assertion.evidence.value


def test_the_walk_passes_proved_relations_in_one_line_each():
    assertion, = analyze(TRANSACTIONS, dialect="duckdb").assertions
    explanation = assertion.explanation
    assert explanation is not None

    def lines(step: Step) -> list[tuple[bool, str]]:
        return [(step.proved, step.text), *(line for inner in step.steps for line in lines(inner))]

    shown = lines(explanation)
    assert (True, "UNION ALL: inputs separated by 'is_card'") in shown
    assert (True, "CTE card_rows: unique on (transaction_id, account_id, user_id, is_card)") in shown
    assert (True, "LEFT JOIN users AS u ON t.user_id = u.user_id: many-to-one") in shown
    # A proved relation's own proof is not walked.
    assert not any("users AS u:" in text for _, text in shown)


@pytest.mark.parametrize(("label", "sql", "expected"), [
    (
        "a union no column separates",
        "CREATE TABLE a (id INTEGER PRIMARY KEY);\nCREATE TABLE b (id INTEGER PRIMARY KEY);\n"
        "SELECT id FROM a UNION ALL SELECT id FROM b\n/**ASSERT UNIQUE(id)**/",
        [(3, "sql", "inputs-not-separated", "UNION ALL: no asserted column separates its inputs")],
    ),
    (
        "a table with no key",
        "CREATE TABLE events (id INTEGER, kind VARCHAR);\nSELECT id FROM events\n/**ASSERT UNIQUE(id)**/",
        [(2, "declare", "no-unique-set", "events: (id) is not a key")],
    ),
    (
        "a table with no CREATE",
        "SELECT id FROM ghosts\n/**ASSERT UNIQUE(id)**/",
        [(1, "declare", "undeclared-table", "ghosts: no CREATE TABLE declares it, so its keys are unknown")],
    ),
    (
        "a GROUP BY key not selected, named by its expression",
        "CREATE TABLE events (id INTEGER, kind VARCHAR, day DATE);\n"
        "SELECT kind, count(*) AS n FROM events GROUP BY kind, day\n/**ASSERT UNIQUE(kind)**/",
        [(2, "sql", "missing-key-columns", "GROUP BY kind, day: (kind) is not a key")],
    ),
    (
        "a QUALIFY that keeps one row per partition",
        "CREATE TABLE events (id INTEGER, kind VARCHAR, day DATE);\n"
        "SELECT id, kind FROM events\nQUALIFY row_number() OVER (PARTITION BY kind, day) = 1\n/**ASSERT UNIQUE(kind)**/",
        [(3, "sql", "missing-key-columns", "one row per (kind, day): (kind) is not a key")],
    ),
    (
        "an EXCEPT ALL keeps its left input's rows",
        "CREATE TABLE a (k INTEGER);\nCREATE TABLE b (k INTEGER PRIMARY KEY);\n"
        "SELECT k FROM a EXCEPT ALL SELECT k FROM b\n/**ASSERT UNIQUE(k)**/",
        [(3, "declare", "no-unique-set", "a: (k) is not a key")],
    ),
    (
        "a computed column",
        "CREATE TABLE users (id INTEGER PRIMARY KEY, email VARCHAR);\nSELECT lower(email) AS e FROM users\n/**ASSERT UNIQUE(e)**/",
        [(2, "sql", "computed-column", "'e' = LOWER(email) may give two rows one value")],
    ),
    (
        "a window column",
        "CREATE TABLE users (id INTEGER PRIMARY KEY);\nSELECT sum(id) OVER (ORDER BY id) AS s FROM users\n/**ASSERT UNIQUE(s)**/",
        [(2, "sqlassert", "opaque-column", "'s' = SUM(id) OVER (ORDER BY id): sqlassert does not model its values")],
    ),
    (
        "a join that repeats the rows the asserted columns fix",
        "CREATE TABLE users (id INTEGER PRIMARY KEY);\nCREATE TABLE emails (user_id INTEGER, email VARCHAR);\n"
        "SELECT u.id, e.email FROM users AS u\nLEFT JOIN emails AS e ON e.user_id = u.id\n/**ASSERT UNIQUE(id)**/",
        [(4, "declare", "no-unique-set (undeclared-key)", "LEFT JOIN emails AS e ON e.user_id = u.id is not many-to-one")],
    ),
    (
        "the same join written from the other input: a many-to-one join repeats no left row",
        "CREATE TABLE users (id INTEGER PRIMARY KEY);\nCREATE TABLE emails (user_id INTEGER, email VARCHAR);\n"
        "SELECT u.id FROM emails AS e\nJOIN users AS u ON e.user_id = u.id\n/**ASSERT UNIQUE(id)**/",
        [(3, "declare", "no-unique-set", "emails AS e: (user_id) is not a key")],
    ),
    (
        "a join whose right input the asserted columns fix, and whose left rows it repeats",
        "CREATE TABLE users (id INTEGER PRIMARY KEY, org_id INTEGER);\nCREATE TABLE orgs (id INTEGER PRIMARY KEY);\n"
        "SELECT o.id FROM orgs AS o\nJOIN users AS u ON u.org_id = o.id\n/**ASSERT UNIQUE(id)**/",
        [(4, "declare", "no-unique-set (undeclared-key)", "JOIN users AS u ON u.org_id = o.id is not many-to-one")],
    ),
    (
        "a join below a scalar subquery: the join is the Cause",
        "CREATE TABLE users (id INTEGER PRIMARY KEY);\nCREATE TABLE emails (user_id INTEGER, email VARCHAR);\n"
        "SELECT u.id, (SELECT max(e.email) FROM emails AS e WHERE e.user_id = u.id) AS m FROM users AS u\n"
        "JOIN emails AS x ON x.user_id = u.id\n/**ASSERT UNIQUE(id)**/",
        [(4, "declare", "no-unique-set (undeclared-key)", "JOIN emails AS x ON x.user_id = u.id is not many-to-one")],
    ),
    (
        "UNNEST repeats its left input's rows",
        "CREATE TABLE events (id INTEGER PRIMARY KEY, tags VARCHAR[]);\nSELECT e.id, t.tag FROM events AS e,\nUNNEST(e.tags) AS t(tag)\n/**ASSERT UNIQUE(id)**/",
        [(3, "sql", "table-function", "JOIN UNNEST(e.tags) AS t(tag) ON TRUE repeats each row of its left input once per row it returns")],
    ),
    (
        "a GROUP BY the asserted columns miss",
        "CREATE TABLE events (id INTEGER, kind VARCHAR, day DATE);\n"
        "SELECT kind, day, count(*) AS n FROM events GROUP BY kind, day\n/**ASSERT UNIQUE(kind)**/",
        [(2, "sql", "missing-key-columns", "GROUP BY kind, day: (kind) is not a key")],
    ),
    (
        "a join on a key whose type sqlassert does not know",
        "CREATE TABLE a (id INTEGER PRIMARY KEY, doc JSON);\nCREATE TABLE b (code VARCHAR PRIMARY KEY);\n"
        "SELECT s.id FROM (SELECT id, json_extract(doc, '$.c') AS code FROM a) AS s\nJOIN b ON b.code = s.code\n"
        "/**ASSERT UNIQUE(id)**/",
        [(4, "sqlassert", "untyped-key (computed)", "JOIN b ON b.code = s.code is not many-to-one")],
    ),
])
def test_each_kind_of_cause(label: str, sql: str, expected: list):
    assert causes(sql) == expected, label


def test_ties_between_closest_keys_are_all_named():
    sql = (
        "CREATE TABLE t (a INTEGER, b INTEGER, c INTEGER, UNIQUE (a, b), UNIQUE (a, c));\n"
        "SELECT a FROM t\n/**ASSERT UNIQUE(a)**/"
    )
    assert details(sql) == ["closest minimal key (a, b), missing b", "closest minimal key (a, c), missing c"]


def test_a_non_null_unique_set_names_the_join_that_pads_its_column():
    sql = (
        "CREATE TABLE a (id INTEGER PRIMARY KEY);\nCREATE TABLE b (id INTEGER PRIMARY KEY, a_id INTEGER NOT NULL UNIQUE);\n"
        "SELECT a.id, b.id AS b_id FROM a\nLEFT JOIN b ON b.a_id = a.id\n/**ASSERT PRIMARY KEY(id, b_id)**/"
    )
    assert causes(sql) == [(4, "sql", "padded", "LEFT JOIN b ON b.a_id = a.id pads 'b_id'")]


# Output ----------------------------------------------------------------------


def run(capsys, *argv: str) -> str:
    main(["check", "--dialect", "duckdb", *argv])
    return capsys.readouterr().out


@pytest.fixture
def program(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "q.sql").write_text(JOINED_ON_USER)
    return "q.sql"


def test_text_lists_the_causes_under_the_finding(program, capsys):
    lines = run(capsys, program).splitlines()
    assert lines[:4] == [
        "q.sql:61:1: error unproved-unique: /**ASSERT UNIQUE(transaction_id, account_id, is_card, user_id)**/ is not proved (UNKNOWN)",
        "    q.sql:33:5: LEFT JOIN accounts AS a ON t.account_id = a.account_id AND t.user_id = a.user_id is not many-to-one"
        "  [sql] no-unique-set (partial-key)",
        "        accounts AS a: (account_id, user_id) is not a key",
        "        closest minimal key (account_id, organisation_id, user_id), missing organisation_id",
    ]


def test_explain_walks_the_relations_down_to_the_causes(program, capsys):
    out = run(capsys, program, "--explain")
    assert "    the final SELECT: not unique on (transaction_id, account_id, is_card, user_id)\n" in out
    assert "\n            q.sql:39:1: CTE card_rows: unique on (transaction_id, account_id, user_id, " in out
    assert "#1" not in out  # The walk replaces the proof tree.


def test_json_gives_each_cause_with_its_location(program, capsys):
    finding, = json.loads(run(capsys, program, "--format", "json"))["findings"]
    cause, = finding["causes"]
    assert cause["tag"] == "sql" and cause["code"] == "no-unique-set (partial-key)"
    assert cause["location"]["line"] == 33 and cause["location"]["column"] == 5


def test_sarif_relates_each_cause_to_where_it_is_written(program, capsys):
    result, = json.loads(run(capsys, program, "--format", "sarif"))["runs"][0]["results"]
    related, = result["relatedLocations"]
    assert related["physicalLocation"]["region"]["startLine"] == 33
    assert "closest minimal key" in result["message"]["text"]


def test_github_adds_a_notice_where_each_cause_is_written(program, capsys):
    error, notice = run(capsys, program, "--format", "github").splitlines()
    assert error.startswith("::error ")
    assert notice.startswith("::notice file=q.sql,line=33,col=5,title=sqlassert cause of unproved-unique::")


# Join markers ------------------------------------------------------------------

USERS = (
    "CREATE TABLE users (id INTEGER PRIMARY KEY, email VARCHAR, org_id INTEGER, status VARCHAR);\n"
    "CREATE TABLE orgs (id INTEGER PRIMARY KEY, name VARCHAR NOT NULL);\n"
    "CREATE TABLE emails (user_id INTEGER, email VARCHAR);\n"
)


def test_many_to_one_follows_the_matched_input_to_its_missing_key():
    sql = USERS + "WITH x AS (SELECT user_id, email FROM emails)\nSELECT u.id FROM users u\n/**ASSERT MANY TO ONE**/ LEFT JOIN x ON x.user_id = u.id"
    assert causes(sql) == [(4, "declare", "no-unique-set", "emails: (user_id) is not a key")]


def test_a_unique_join_says_why_each_direction_fails():
    sql = USERS + "SELECT u.id FROM users u\n/**ASSERT UNIQUE**/ JOIN emails e ON e.email = u.email"
    assert causes(sql) == [
        (5, "declare", "no-unique-set (undeclared-key)", "JOIN emails AS e ON e.email = u.email is not many-to-one"),
        (5, "declare", "no-unique-set (undeclared-key)", "JOIN emails AS e ON e.email = u.email is not one-to-many"),
    ]


def test_one_to_many_names_the_left_input_key():
    sql = USERS + "SELECT u.id FROM emails e\n/**ASSERT ONE TO MANY**/ JOIN users u ON e.user_id = u.id"
    assert causes(sql) == [(5, "declare", "no-unique-set (undeclared-key)", "JOIN users AS u ON e.user_id = u.id is not one-to-many")]
    assert details(sql) == ["emails AS e: (user_id) is not a key", "it has no Unique Set: declare one if it holds"]


# NOT NULL ----------------------------------------------------------------------


@pytest.mark.parametrize(("label", "select", "expected"), [
    (
        "a padding join",
        "WITH x AS (SELECT u.id, o.name FROM users u\nLEFT JOIN orgs o ON o.id = u.org_id)\nSELECT id, name FROM x /**ASSERT NOT NULL(name)**/",
        [(5, "sql", "padded", "LEFT JOIN orgs AS o ON o.id = u.org_id pads 'name'")],
    ),
    (
        "a nullable table column, where it is read",
        "SELECT id, email FROM users\n/**ASSERT NOT NULL(email)**/",
        [(4, "declare", "nullable-column", "users: 'email' is nullable")],
    ),
    (
        "a CASE with no ELSE, and a NULL literal",
        "SELECT CASE status WHEN 'a' THEN 1 END AS s, NULL AS z FROM users\n/**ASSERT NOT NULL(s, z)**/",
        [
            (4, "sql", "case-without-else", "'s': a CASE with no ELSE is NULL where no WHEN matches (CASE status WHEN 'a' THEN 1 END)"),
            (4, "sql", "null-literal", "'z' is NULL where it takes a NULL literal"),
        ],
    ),
    (
        "a UNION input",
        "SELECT id FROM users UNION ALL\nSELECT org_id FROM users\n/**ASSERT NOT NULL(id)**/",
        [(5, "declare", "nullable-column", "users: 'org_id' is nullable")],
    ),
])
def test_each_null_source_is_a_cause(label: str, select: str, expected: list):
    assert causes(USERS + select) == expected, label


def test_exactly_one_names_a_nullable_left_column():
    sql = USERS + "SELECT u.id FROM users u\n/**ASSERT EXACTLY ONE**/ LEFT JOIN orgs o ON o.id = u.org_id"
    assert (4, "declare", "nullable-column", "users AS u: 'org_id' is nullable") in causes(sql)


def test_null_elements_name_the_column_to_declare():
    sql = "CREATE TABLE events (id INTEGER, tags VARCHAR[]);\nSELECT id, tags FROM events\n/**ASSERT NOT NULL ELEMENTS(tags)**/"
    assert causes(sql) == [(2, "declare", "nullable-elements", "events: 'tags' may hold a NULL element")]


# DETERMINES --------------------------------------------------------------------


@pytest.mark.parametrize(("label", "select", "expected"), [
    (
        "through a join that is not many-to-one",
        "WITH x AS (SELECT u.id, e.email FROM users u\nJOIN emails e ON e.user_id = u.id)\nSELECT * FROM x /**ASSERT DETERMINES(id -> email)**/",
        [(5, "declare", "no-unique-set (undeclared-key)", "JOIN emails AS e ON e.user_id = u.id is not many-to-one")],
    ),
    (
        "a table column the determinant is no key of",
        "SELECT status, email FROM users\n/**ASSERT DETERMINES(status -> email)**/",
        [(4, "sql", "missing-key-columns", "users: (status) is not a key")],
    ),
    (
        "an aggregate over groups the determinant does not fix",
        "SELECT org_id, count(*) AS n FROM users\nGROUP BY org_id, status /**ASSERT DETERMINES(org_id -> n)**/",
        [(5, "sql", "missing-key-columns", "GROUP BY org_id, status: (org_id) is not a key")],
    ),
])
def test_determines_walks_to_where_the_value_is_lost(label: str, select: str, expected: list):
    assert causes(USERS + select) == expected, label


# FOREIGN KEY -------------------------------------------------------------------

KEYED_USERS = (
    "CREATE TABLE orgs (id INTEGER PRIMARY KEY, name VARCHAR NOT NULL, region VARCHAR);\n"
    "CREATE TABLE users (id INTEGER PRIMARY KEY, org_id INTEGER REFERENCES orgs(id), status VARCHAR);\n"
)


@pytest.mark.parametrize(("label", "select", "expected"), [
    (
        "a table with no Foreign Key, where it is read",
        "CREATE TABLE plain (id INTEGER, org_id INTEGER);\nSELECT p.id, p.org_id FROM plain p\n/**ASSERT FOREIGN KEY(org_id) REFERENCES orgs(id)**/",
        [(4, "declare", "no-foreign-key", "plain AS p: no known Foreign Key from plain('org_id') to orgs('id')")],
    ),
    (
        "a referenced relation that drops rows",
        "WITH o AS (SELECT * FROM orgs\nWHERE region = 'eu')\nSELECT u.id, u.org_id FROM users u /**ASSERT FOREIGN KEY(org_id) REFERENCES o(id)**/",
        [
            (5, "declare", "no-foreign-key", "users AS u: no known Foreign Key from users('org_id') to o('id'); these columns reference orgs('id')"),
            (4, "sql", "narrowed-reference", "WHERE region = 'eu' may drop referenced rows"),
        ],
    ),
    (
        "a computed referencing column",
        "SELECT u.id, u.org_id + 0 AS k FROM users u\n/**ASSERT FOREIGN KEY(k) REFERENCES orgs(id)**/",
        [(3, "sql", "not-passed-through", "'k' = u.org_id + 0 is computed, so no Foreign Key carries over to it")],
    ),
    (
        "a referenced set that is not a Unique Set",
        "SELECT u.id, u.org_id FROM users u\n/**ASSERT FOREIGN KEY(org_id) REFERENCES orgs(name)**/",
        [
            (3, "declare", "no-foreign-key", "users AS u: no known Foreign Key from users('org_id') to orgs('name'); these columns reference orgs('id')"),
            (None, "sql", "missing-key-columns", "orgs: (name) is not a key"),
        ],
    ),
])
def test_foreign_key_causes(label: str, select: str, expected: list):
    assert causes(KEYED_USERS + select) == expected, label


def test_exactly_one_names_the_missing_foreign_key():
    sql = USERS + "SELECT u.id FROM users u\n/**ASSERT EXACTLY ONE**/ LEFT JOIN orgs o ON o.id = u.org_id"
    assert (4, "declare", "no-foreign-key", "users AS u: no known Foreign Key from users('org_id') to o('id') or orgs('id')") in causes(sql)


# ENUM and EXHAUSTIVE -----------------------------------------------------------


@pytest.mark.parametrize(("label", "sql", "expected"), [
    (
        "a table column with no domain, where it is read",
        USERS + "WITH x AS (SELECT id, status FROM users)\nSELECT id, status FROM x /**ASSERT ENUM(status IN ('a', 'b'))**/",
        [(4, "declare", "not-enumerated", "users: 'status' is not enumerated")],
    ),
    (
        "a computed value",
        "CREATE TABLE t (id INTEGER, s VARCHAR);\nSELECT id, lower(s) AS k FROM t\n/**ASSERT ENUM(k IN ('a', 'b'))**/",
        [(2, "sql", "computed-value", "LOWER(s): its values are not enumerated")],
    ),
    (
        "values a CHECK and a literal admit",
        "CREATE TABLE t (id INTEGER, s VARCHAR CHECK (s IN ('a', 'b', 'c')));\nSELECT id, coalesce(s, 'z') AS k FROM t\n/**ASSERT ENUM(k IN ('a', 'b'))**/",
        [(2, "sql", "unlisted-value", "'k' may be 'c', 'z', which the ENUM does not list")],
    ),
    (
        "a value a DECLARE ENUM admits that no WHEN lists",
        "CREATE TABLE orders (id INTEGER PRIMARY KEY, status VARCHAR);\nWITH o AS (SELECT * FROM orders\n"
        "/**DECLARE ENUM(status IN ('new', 'paid', 'refunded'))**/)\nSELECT id,\n"
        "/**ASSERT EXHAUSTIVE**/ CASE status WHEN 'new' THEN 1 WHEN 'paid' THEN 2 END AS s FROM o",
        [(5, "sql", "unlisted-value", "status may be 'refunded', which no WHEN arm lists")],
    ),
])
def test_domain_causes(label: str, sql: str, expected: list):
    assert causes(sql) == expected, label


def test_an_unlisted_value_names_where_it_comes_from():
    sql = "CREATE TABLE t (id INTEGER, s VARCHAR CHECK (s IN ('a', 'b', 'c')));\nSELECT id, coalesce(s, 'z') AS k FROM t\n/**ASSERT ENUM(k IN ('a', 'b'))**/"
    assert details(sql)[:2] == ["'c' comes from the CHECK on 's' in t", "'z' comes from the literal 'z'"]


def test_an_untyped_key_names_where_its_type_is_lost():
    sql = (
        "CREATE TABLE a (id INTEGER PRIMARY KEY, doc JSON);\nCREATE TABLE b (code VARCHAR PRIMARY KEY);\n"
        "SELECT s.id FROM (SELECT id, json_extract(doc, '$.c') AS code FROM a) AS s\nJOIN b ON b.code = s.code\n/**ASSERT UNIQUE(id)**/"
    )
    assert causes(sql) == [(4, "sqlassert", "untyped-key (computed)", "JOIN b ON b.code = s.code is not many-to-one")]
    assert details(sql) == ["'code' = doc -> '$.c' (line 3) has no type sqlassert knows: no result type is known for its function"]


@pytest.mark.parametrize(("key", "why"), [
    ("CASE WHEN id > 0 THEN concat(doc, 'a') ELSE 'b' END", "CONCAT(doc, 'a') has no result type sqlassert knows"),
    ("array_length(doc) + 1", "ARRAY_LENGTH(doc) has no result type sqlassert knows"),
    ("my_udf(doc)", "sqlassert does not model it"),
])
def test_an_untyped_key_says_why_its_type_is_unknown(key: str, why: str):
    sql = (
        "CREATE TABLE a (id INTEGER PRIMARY KEY, doc JSON);\nCREATE TABLE b (code VARCHAR PRIMARY KEY);\n"
        f"SELECT s.id FROM (SELECT id, {key} AS code FROM a) AS s\nJOIN b ON b.code = s.code\n/**ASSERT UNIQUE(id)**/"
    )
    [detail] = details(sql)
    assert detail.endswith(f"has no type sqlassert knows: {why}"), detail
