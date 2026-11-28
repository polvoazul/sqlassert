"""`minimal_keys`: the minimal Unique Sets of a relation, smallest first.

The dbt plugin's added tests and the join Hazards enumerate keys through it.
"""

from __future__ import annotations

from pytest import MonkeyPatch

from sqlassert import ir
from sqlassert.ir.convert import IrParser
from sqlassert.python_engine import Engine
from sqlassert.rules import uniqueness
from sqlassert.sql_parse import SqlParser


def keys_of(sql: str, name: str) -> list[tuple[str, ...]]:
    conversion = IrParser("duckdb").parse(SqlParser("duckdb").parse(sql))
    relation, = (relation for relation in conversion.program.named_relations if relation.name == name)
    with Engine().session(conversion.program, conversion.knowledge):
        return [tuple(column.name for column in key) for key in uniqueness.minimal_keys(relation)]


def test_a_composite_primary_key_is_one_key():
    sql = "CREATE TABLE order_items (order_id INTEGER, line_no INTEGER, PRIMARY KEY (order_id, line_no));"

    assert keys_of(sql, "order_items") == [("order_id", "line_no")]


def test_only_minimal_keys_are_listed():
    sql = """
        CREATE TABLE t (id INTEGER PRIMARY KEY, name VARCHAR);
        CREATE VIEW v AS SELECT id, name FROM t /**ASSERT UNIQUE(id, name)**/;
    """

    assert keys_of(sql, "v") == [("id",)]


def test_every_minimal_key_is_listed():
    sql = "CREATE TABLE t (id INTEGER PRIMARY KEY, email VARCHAR UNIQUE, a INTEGER, b INTEGER, UNIQUE (a, b));"

    assert keys_of(sql, "t") == [("id",), ("email",), ("a", "b")]


def test_composite_keys_that_share_a_column_are_all_listed():
    sql = "CREATE TABLE t (a INTEGER, b INTEGER, c INTEGER, d INTEGER, UNIQUE (a, b), UNIQUE (a, c));"

    assert keys_of(sql, "t") == [("a", "b"), ("a", "c")]


def _wide_join_chain(key: str) -> tuple[str, str, int]:
    payload_width = 36
    payload = ", ".join(f"value_{index} INTEGER" for index in range(payload_width))
    sql = f"""
        CREATE TABLE events (id INTEGER NOT NULL, part INTEGER NOT NULL, {payload});
        CREATE TABLE labels (id INTEGER PRIMARY KEY);
        CREATE VIEW upstream AS SELECT * FROM events /**DECLARE UNIQUE({key})**/;
    """
    source = "upstream"
    for index in range(3):
        stage = f"stage_{index}"
        sql += f"CREATE VIEW {stage} AS SELECT a.* FROM {source} a JOIN labels b ON a.id = b.id;\n"
        source = stage
    return sql, source, payload_width


def _count_probes(monkeypatch: MonkeyPatch, source: str) -> list[int]:
    closure = uniqueness._closure
    probes = [0]

    def count_probes(relation, columns, definite):
        if isinstance(relation, ir.NamedRelation) and relation.name == source:
            probes[0] += 1
        return closure(relation, columns, definite)

    monkeypatch.setattr(uniqueness, "_closure", count_probes)
    return probes


def test_a_wide_join_chain_prunes_the_search_after_finding_its_only_key(monkeypatch: MonkeyPatch):
    sql, source, payload_width = _wide_join_chain("id")
    probes = _count_probes(monkeypatch, source)

    assert keys_of(sql, source) == [("id",)]
    assert probes[0] <= 2 * (payload_width + 1)


def test_a_wide_join_chain_finds_its_only_composite_key_without_searching_combinations(monkeypatch: MonkeyPatch):
    sql, source, payload_width = _wide_join_chain("id, part")
    probes = _count_probes(monkeypatch, source)

    assert keys_of(sql, source) == [("id", "part")]
    assert probes[0] <= 3 * (payload_width + 2)
