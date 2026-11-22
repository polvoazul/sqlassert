"""Why a Unique Set assertion is UNKNOWN: its Causes (`rules/causes.py`)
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
        [(None, "sql", "inputs-not-separated", "UNION ALL: no asserted column separates its inputs")],
    ),
    (
        "a table with no key",
        "CREATE TABLE events (id INTEGER, kind VARCHAR);\nSELECT id FROM events\n/**ASSERT UNIQUE(id)**/",
        [(2, "declare", "no-unique-set", "events: (id) is not a key")],
    ),
    (
        "a GROUP BY the asserted columns miss",
        "CREATE TABLE events (id INTEGER, kind VARCHAR, day DATE);\n"
        "SELECT kind, day, count(*) AS n FROM events GROUP BY kind, day\n/**ASSERT UNIQUE(kind)**/",
        [(None, "sql", "missing-key-columns", "the final SELECT: (kind) is not a key")],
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
    assert causes(sql) == [(None, "sql", "nullable", "'b_id' may be NULL")]
    assert details(sql) == ["LEFT JOIN b ON b.a_id = a.id pads it"]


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
