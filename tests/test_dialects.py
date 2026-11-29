"""Dialect semantics that need more than an outcome: unenforced keys as
Knowledge, parsing, and the defaults for a dialect not listed. Outcomes per
dialect are in `tests/dialect_*.sqltest`."""

from __future__ import annotations

import sqlglot
from sqlglot import exp

from sqlassert import Outcome, analyze, suggest
from sqlassert.dialects import DialectSemantics, semantics
from sqlassert.sql_parse import sqlassert_dialect

BIGQUERY = """
CREATE TABLE t (id INT64 NOT NULL, PRIMARY KEY (id) NOT ENFORCED);
CREATE TABLE o (id INT64, t_id INT64, FOREIGN KEY (t_id) REFERENCES t (id) NOT ENFORCED);
"""


def test_an_unenforced_key_is_knowledge_with_no_warning():
    report = analyze(BIGQUERY + "SELECT t_id FROM o /**ASSERT FOREIGN KEY(t_id) REFERENCES t(id)**/", dialect="bigquery")

    assertion, = report.assertions
    assert assertion.outcome is Outcome.PROVED and assertion.evidence is not None
    assert "Declared" not in assertion.evidence.explain()
    assert report.warnings == ()


def test_suggest_uses_an_unenforced_key():
    suggestions = suggest(BIGQUERY + "SELECT o.id FROM o JOIN t ON t.id = o.t_id", dialect="bigquery").suggestions

    assert "/**ASSERT MANY TO ONE**/" in [item.marker for item in suggestions]


def test_mysql_pipes_parse_as_or():
    select = sqlglot.parse_one("SELECT a || b, a OR b FROM t", read=sqlassert_dialect("mysql"))

    pipes, disjunction = select.expressions
    assert isinstance(pipes, exp.Or) and pipes == disjunction


def test_pipes_are_concatenation_elsewhere():
    select = sqlglot.parse_one("SELECT a || b FROM t", read=sqlassert_dialect("postgres"))

    assert isinstance(select.expressions[0], exp.DPipe)


def test_a_dialect_not_listed_gets_cautious_semantics():
    assert semantics("tsql") == DialectSemantics()
    assert semantics("spark2") == DialectSemantics()  # Older versions are not modelled (ADR 0006).
    assert not DialectSemantics().checked_arithmetic and not DialectSemantics().text_is_binary
    assert DialectSemantics().pipes is None
