"""`minimal_keys`: the minimal Unique Sets of a relation, smallest first.

Suggestions and the join Hazards enumerate keys through it.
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


def _exhaustive_keys(relation: ir.RelationExpr, max_size: int = 3) -> list[tuple[ir.OutputColumn, ...]]:
    """What `minimal_keys` must find, by brute force: every minimal set of up
    to `max_size` columns, smallest first in output order; when none, all the
    columns, each dropped in output order while the rest stay unique."""
    from itertools import combinations

    from sqlassert.rules.column_set import RowIdentity

    columns = relation.output_columns

    def unique(members: tuple[ir.OutputColumn, ...]) -> bool:
        closure = uniqueness._closure(relation, frozenset(members), frozenset(members))
        return RowIdentity(relation) in closure.value.columns

    keys = [
        members
        for size in range(1, max_size + 1)
        for members in combinations(columns, size)
        if unique(members)
    ]
    keys = [key for key in keys if not any(set(other) < set(key) for other in keys)]
    if keys or not unique(columns):
        return keys
    members = columns
    for column in columns:
        rest = tuple(other for other in members if other is not column)
        if rest and unique(rest):
            members = rest
    return [members]


def test_the_pruned_search_finds_what_an_exhaustive_one_does():
    import random

    names = "abcdefg"
    shuffled = random.Random(79)
    schemas = [
        ["a, b", "b, c", "c, d, e"],
        ["a, b, c", "a, d", "e"],
        ["a, b, c, d"],
        ["b, c, d, e", "a, c, d, f"],
        ["a, b", "a, c", "b, c"],
        [],
    ]
    for _ in range(40):
        schemas.append([
            ", ".join(sorted(shuffled.sample(names, shuffled.randint(1, 5))))
            for _ in range(shuffled.randint(1, 4))
        ])
    for keys in schemas:
        declared = "".join(f", UNIQUE ({key})" for key in keys)
        sql = f"CREATE TABLE t ({', '.join(f'{name} INTEGER' for name in names)}{declared});"
        conversion = IrParser("duckdb").parse(SqlParser("duckdb").parse(sql))
        (relation,) = conversion.program.named_relations
        with Engine().session(conversion.program, conversion.knowledge, search_budget=0):
            assert uniqueness.minimal_keys(relation) == _exhaustive_keys(relation), keys


def test_a_singleton_search_over_the_budget_is_skipped_like_any_other():
    sql = "CREATE TABLE t (a INTEGER UNIQUE, b INTEGER UNIQUE, c INTEGER UNIQUE, d INTEGER UNIQUE);"
    conversion = IrParser("duckdb").parse(SqlParser("duckdb").parse(sql))
    (relation,) = conversion.program.named_relations
    with Engine().session(conversion.program, conversion.knowledge, search_budget=1) as arena:
        keys = uniqueness.minimal_keys(relation)

    assert [tuple(column.name for column in key) for key in keys] == [("d",)]
    assert arena.over_budget == {relation: (1, 4)}
