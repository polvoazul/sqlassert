"""A data test read as the Property its compiled SQL checks (issue 82): the
shapes read, the near misses that must not be, and a project's own generic
and singular tests through `dbt compile`."""

from __future__ import annotations

from pathlib import Path

import pytest

from sqlassert_dbt import Status, analyze_project
from sqlassert_dbt.expectations import expectations
from sqlassert_dbt.manifest import load_manifest
from sqlassert_dbt.test_sql import Reading, Relations, read_test_sql
from sqlassert.ir.model import LiteralValue
from sqlassert.reporting import Outcome
from dbt_runs import copy_source, dbt

M = '"db"."main"."m"'
P = '"db"."main"."p"'


def read(sql: str, dialect: str = "duckdb") -> Reading | str:
    return read_test_sql(sql, M, Relations(dialect, {M: "model.m", P: "model.p"}))


_ANTI_JOIN = f"with child as (select c as from_field from {M} where c is not null), parent as (select f as to_field from {P} where true)"


@pytest.mark.parametrize(("sql", "expected"), [
    # dbt's own tests, as they compile.
    (f"select c as unique_field, count(*) as n_records from {M} where c is not null group by c having count(*) > 1",
     Reading("unique", "unique", ("c",))),
    (f"select c from {M} where c is null", Reading("not_null", "not_null", ("c",))),
    (f"with all_values as (select c as value_field, count(*) as n_records from {M} group by c)\n"
     "select * from all_values where value_field not in ('a', 'b')",
     Reading("enum", "enum", ("c",), (LiteralValue("string", "a"), LiteralValue("string", "b")))),
    # dbt's `where:` config: the tested relation behind a filtering subquery.
    (f"select c from (select * from {M} where x > 1) dbt_subquery where c is null", Reading("not_null", "not_null", ("c",), filters=("x > 1",))),
    # dbt_utils.unique_combination_of_columns: NULL counts equal to NULL.
    (f"with validation_errors as (select a, b from {M} group by a, b having count(*) > 1) select * from validation_errors",
     Reading("key", "unique", ("a", "b"))),
    # Wrappers that filter a batch window, as stellar-dbt-public's incremental_* tests do.
    (f"select c as unique_field from {M} where true and c is not null and closed_at >= '2024-01-01'\n"
     "qualify row_number() over (partition by c) > 1", Reading("unique", "unique", ("c",), filters=("closed_at >= '2024-01-01'",))),
    (f"select a, b from {M} where true qualify row_number() over (partition by a, b order by a) > 1", Reading("key", "unique", ("a", "b"))),
    (f"select c from {M} where true and c is null and (d = 1 or e = 2)", Reading("not_null", "not_null", ("c",), filters=("(d = 1 OR e = 2)",))),
    (f"with all_values as (select c as value_field, count(*) as n_records from {M} where true and d > 0 group by c)\n"
     "select value_field from all_values where value_field not in (1, -2)",
     Reading("enum", "enum", ("c",), (LiteralValue("numeric", "1"), LiteralValue("numeric", "-2")), filters=("d > 0",))),
    # `c is not null` rejects no row a check of c fails.
    (f"select c from {M} where c is not null and c not in (true)", Reading("enum", "enum", ("c",), (LiteralValue("boolean", "TRUE"),))),
    # A key filtered not null on some of its columns only.
    (f"select a, b from {M} where a is not null group by a, b having count(*) > 1", Reading("key", "unique", ("a", "b"))),
    # Projections, qualified columns and a CTE that renames.
    (f"with t as (select c as k from {M} where x = 1) select k from t where k is null", Reading("not_null", "not_null", ("c",), filters=("x = 1",))),
    (f"select t.c from {M} as t where t.c is null", Reading("not_null", "not_null", ("c",))),
    (f"select 1 from {M} where c is null", Reading("not_null", "not_null", ("c",))),
    # count(1) counts rows like count(*); `not (c in ...)` is `c not in ...`.
    (f"select c from {M} group by c having count(1) > 1", Reading("key", "unique", ("c",))),
    (f"select c from {M} where not (c in ('a'))", Reading("enum", "enum", ("c",), (LiteralValue("string", "a"),))),
    # A row number filtered `> 1` outside the query that numbers.
    (f"select * from (select c, row_number() over (partition by c) as rn from {M} where c is not null) t where rn > 1",
     Reading("unique", "unique", ("c",))),
    (f"with n as (select c, d, row_number() over (partition by c order by d) as rn from {M}) select c from n where rn > 1 and d = 1",
     Reading("key", "unique", ("c",), filters=("d = 1",))),
    # dbt's relationships: the children with no parent.
    (f"{_ANTI_JOIN} select from_field from child left join parent on child.from_field = parent.to_field where parent.to_field is null",
     Reading("coverage", "coverage", ("c",), referenced="model.p", referenced_columns=("f",))),
    (f"select m.c from {M} m left join {P} p on p.f = m.c where p.f is null and m.c is not null and m.d > 0",
     Reading("coverage", "coverage", ("c",), filters=("m.d > 0",), referenced="model.p", referenced_columns=("f",))),
    (f"select m.c from {M} m left join {M} p on m.c = p.k where p.k is null and m.c is not null",
     Reading("coverage", "coverage", ("c",), referenced="model.m", referenced_columns=("k",))),
])
def test_a_shape_is_read_as_its_property(sql, expected):
    assert read(sql) == expected


_HAVING, _QUALIFY, _NONE = "its HAVING is not", "its QUALIFY is not", "none of the shapes"

# Each would make a false proof (or declaration) if read as the shape it resembles.
NEAR_MISSES = {
    # Thresholds that are not "more than one row".
    "having > 0": (f"select c from {M} group by c having count(*) > 0", _HAVING),
    "having > 2": (f"select c from {M} group by c having count(*) > 2", _HAVING),
    "having >= 1": (f"select c from {M} group by c having count(*) >= 1", _HAVING),
    "count(c)": (f"select c from {M} group by c having count(c) > 1", _HAVING),
    "count(distinct)": (f"select c from {M} group by c having count(distinct d) > 1", _HAVING),
    "having or": (f"select c from {M} group by c having count(*) > 1 or true", _HAVING),
    "row_number > 0": (f"select c from {M} qualify row_number() over (partition by c) > 0", _QUALIFY),
    "rank": (f"select c from {M} qualify rank() over (partition by c) > 1", _QUALIFY),
    "no partition": (f"select c from {M} qualify row_number() over (order by c) > 1", _QUALIFY),
    "qualify or": (f"select c from {M} qualify row_number() over (partition by c) > 1 or d = 1", _QUALIFY),
    "count(*) over": (f"select c from {M} qualify count(*) over (partition by c) > 1", _QUALIFY),
    "rn > 0": (f"select * from (select c, row_number() over (partition by c) as rn from {M}) t where rn > 0", _NONE),
    # Checks other than the shapes'.
    "is not null": (f"select c from {M} where c is not null", _NONE),
    "in": (f"select c from {M} where c in ('a')", _NONE),
    "not (is null)": (f"select c from {M} where not (c is null)", _NONE),
    "or": (f"select c from {M} where c is null or d = 1", _NONE),
    "an expression": (f"select c from {M} where lower(c) is null", "not a column"),
    "two checks": (f"select c from {M} where c is null and d is null", "more than one condition"),
    "NULL among the values": (f"select c from {M} where c not in ('a', null)", "holds NULL"),
    "NOT IN a query": (f"select c from {M} where c not in (select c from {M})", "reads a query"),
    "NOT IN a column": (f"select c from {M} where c not in (d)", "holds d"),
    # One row even of no rows, rows added, or another relation read.
    "count without group": (f"select count(*) from {M} where c is null", "COUNT(*)"),
    "max without group": (f"select max(c) from {M} where c is null", "MAX(c)"),
    "union": (f"select c from {M} where c is null union all select 1", "not one SELECT"),
    "inner join": (f"select c from {M} join {P} on true group by c having count(*) > 1", "one LEFT JOIN"),
    "cross join": (f"select c from {M} cross join unnest([1, 2]) group by c having count(*) > 1", "one LEFT JOIN"),
    "another relation": (f'select c from "db"."main"."other" where c is null', "not the tested relation"),
    "another schema": (f'select c from "db"."other"."m" where c is null', "not the tested relation"),
    "another qualifier": (f"select c from {M} where o.c is null", "another relation"),
    "a sample": (f"select c from {M} using sample 10 where c is null", "not read"),
    "a renamed derived table": (f"select c from (select c from {M}) t(c) where c is null", "derived table not read"),
    # Uniqueness over groups, not rows.
    "grouped source": (f"with g as (select c from {M} group by c) select c from g group by c having count(*) > 1", "groups of a grouped"),
    "distinct source": (f"with g as (select distinct c from {M}) select c from g group by c having count(*) > 1", "(distinct)"),
    "numbered groups": (
        f"select * from (select c, row_number() over (partition by c) as rn from (select c from {M} group by c, d) g) t where rn > 1",
        "groups of a grouped",
    ),
    "distinct numbered": (f"select * from (select distinct c, row_number() over (partition by c) as rn from {M}) t where rn > 1", "(distinct)"),
    "star beside a number": (f"select * from (select *, row_number() over (partition by c) as rn from {M}) t where rn > 1", "* and more"),
    # A name that may be an alias of something else.
    "coalesce alias": (f"select coalesce(c, d) as c from {M} where c is null", "COALESCE"),
    "alias in where": (f"select d as c from {M} where c is null", "also names an expression"),
    "alias in group by": (f"select d as c from {M} group by c having count(*) > 1", "also names an expression"),
    "renaming cte": (f"with t as (select d as c, c as e from {M}) select c from t where e is null and c is null", "more than one condition"),
    "computed cte column": (f"with t as (select d + 1 as c from {M}) select c from t where c is null", "d + 1"),
    # CTE scope: a CTE sees only those before it, and names compare as the dialect does.
    "forward CTE": (f"with a as (select * from b), b as (select * from {M} where c is null) select * from a", "it reads b"),
    # Narrowing or reshaping a query of failing rows.
    "filtered failing rows": (f"with v as (select c from {M} group by c having count(*) > 1) select * from v where c > 1", "query of failing rows"),
    "counted failing rows": (f"with v as (select c from {M} group by c having count(*) > 1) select count(*) from v", "COUNT(*)"),
    "limit": (f"select c from {M} where c is null limit 10", "(limit)"),
    "recursive": (f"with recursive t as (select c from {M}) select c from t where c is null", "recursive"),
    "no from": ("select 1", "reads no relation"),
    "two statements": (f"select c from {M} where c is null; select 1", "not one SELECT"),
    "not sql": ("not sql at all (", "cannot be parsed"),
    # Anti-joins that do not keep exactly the children with no parent.
    "distinct child": (_ANTI_JOIN.replace("select c as", "select distinct c as") + " select from_field from child left join parent on child.from_field = parent.to_field where parent.to_field is null", "(distinct)"),
    "distinct on parent": (_ANTI_JOIN.replace("select f as", "select distinct on (g) f as") + " select from_field from child left join parent on child.from_field = parent.to_field where parent.to_field is null", "(distinct)"),
    "filtered parent": (
        f"select m.c from {M} m left join (select f from {P} where g = 1) p on m.c = p.f where p.f is null and m.c is not null",
        "filters the parent",
    ),
    "grouped child": (
        f"select m.c from (select c from {M} where c is not null group by c) m left join {P} p on m.c = p.f where p.f is null",
        "child is grouped",
    ),
    "numbered parent": (
        f"select m.c from {M} m left join (select f from {P} qualify row_number() over (partition by f) > 1) p on m.c = p.f "
        "where p.f is null and m.c is not null", "parent is grouped",
    ),
    "another parent column": (f"select m.c from {M} m left join {P} p on m.c = p.f where p.g is null and m.c is not null", "more than the child's"),
    "or with the parent": (f"select m.c from {M} m left join {P} p on m.c = p.f where (p.f is null or true) and m.c is not null", "more than the child's"),
    "a filter on parent and child": (
        f"select m.c from {M} m left join {P} p on m.c = p.f where p.f is null and m.c is not null and m.x = p.g", "more than the child's",
    ),
    "children with NULL kept": (f"select m.c from {M} m left join {P} p on m.c = p.f where p.f is null", "NULL c"),
    "no parent check": (f"select m.c from {M} m left join {P} p on m.c = p.f where m.c is not null", "no parent"),
    "inner join to a parent": (f"select m.c from {M} m join {P} p on m.c = p.f where p.f is null and m.c is not null", "one LEFT JOIN"),
    "full join": (f"select m.c from {M} m full join {P} p on m.c = p.f where p.f is null and m.c is not null", "one LEFT JOIN"),
    "using": (f"select * from {M} m left join {P} p using (c) where p.c is null and m.c is not null", "one LEFT JOIN"),
    "on with more": (f"select m.c from {M} m left join {P} p on m.c = p.f and 1 = 1 where p.f is null and m.c is not null", "not child.column"),
    "null-safe on": (f"select m.c from {M} m left join {P} p on m.c is not distinct from p.f where p.f is null and m.c is not null", "not child.column"),
    "cast on": (f"select m.c from {M} m left join {P} p on cast(m.c as int) = p.f where p.f is null and m.c is not null", "CAST"),
    "one name": (f'select m.c from {M} "M" left join {P} m on "M".c = m.f where m.f is null and "M".c is not null', "one name"),
    "unqualified filter": (f"select m.c from {M} m left join {P} p on m.c = p.f where p.f is null and c is not null", "more than the child's"),
    "window over the join": (f"select m.c, count(*) over () from {M} m left join {P} p on m.c = p.f where p.f is null and m.c is not null", "COUNT(*) OVER"),
    "unknown parent": (f'select m.c from {M} m left join "db"."main"."q" p on m.c = p.f where p.f is null and m.c is not null', "not the tested relation"),
}


@pytest.mark.parametrize(("sql", "why"), NEAR_MISSES.values(), ids=NEAR_MISSES.keys())
def test_a_near_miss_is_not_read(sql, why):
    found = read(sql)
    assert isinstance(found, str), found
    assert why in found


def test_a_cte_name_compares_as_the_dialect_does():
    # In Postgres `x` is not the CTE "X": it names a table.
    quoted = f'with "X" as (select * from {M} where c is null) select * from '
    assert isinstance(read(quoted + "x", "postgres"), str)
    assert read(quoted + '"X"', "postgres") == Reading("not_null", "not_null", ("c",))
    assert read(f"with X as (select * from {M} where c is null) select * from x", "postgres") == Reading("not_null", "not_null", ("c",))
    # A CTE sees the ones before it.
    assert read(f"with b as (select * from {M} where c is null), a as (select * from b) select * from a") == Reading("not_null", "not_null", ("c",))


# Each shape, its column written once as the dialect folds it and once not:
# in ClickHouse `K` is not `k`, in Snowflake `"k"` is not `k` (which is `K`).
_CASED = {
    "clickhouse": ("k", "K"),
    "snowflake": ('"K"', '"k"'),
}


@pytest.mark.parametrize("dialect", _CASED)
def test_a_column_compares_as_the_dialect_does(dialect: str):
    same, other = _CASED[dialect]
    def shapes(checked: str) -> dict[str, str]:
        return {
            "group": f"select k from {M} where {checked} is not null group by k having count(*) > 1",
            "qualify": f"select k from {M} where {checked} is not null qualify row_number() over (partition by k) > 1",
            "numbered": f"select * from (select k, row_number() over (partition by k) as rn from {M} where {checked} is not null) n where rn > 1",
            "enum": f"select k from {M} where k not in ('a') and {checked} is not null",
        }
    for shape, sql in shapes(same).items():
        found = read(sql, dialect)
        assert isinstance(found, Reading) and found.filters == (), (shape, found)
        assert found.asserted == ("enum" if shape == "enum" else "unique"), shape
    for shape, sql in shapes(other).items():
        found = read(sql, dialect)
        # Another column's filter narrows the rows checked: a NULL key may repeat.
        assert isinstance(found, Reading) and found.filters == (f"{other} IS NOT NULL",), (shape, found)
        assert found.asserted == ("enum" if shape == "enum" else "key"), shape
    # A coverage test must check every non-NULL child value.
    child = f"with child as (select k as from_field from {M} where {{}} is not null), parent as (select f as to_field from {P})"
    tail = " select from_field from child left join parent on child.from_field = parent.to_field where parent.to_field is null"
    k, f = ("K", "F") if dialect == "snowflake" else ("k", "f")
    assert read(child.format(same) + tail, dialect) == Reading("coverage", "coverage", (k,), referenced="model.p", referenced_columns=(f,))
    assert isinstance(read(child.format(other) + tail, dialect), str)


def test_is_not_null_reads_in_every_form():
    # SQLGlot reads Postgres' `c is not null` as a negated IS, others' as NOT (c IS NULL).
    for dialect in ("postgres", "duckdb"):
        for checked in ("c is not null", "not (c is null)"):
            assert read(f"select c from {M} where {checked} group by c having count(*) > 1", dialect) == Reading("unique", "unique", ("c",))
            assert read(f"select c from {M} where {checked} and c not in ('a')", dialect) == Reading(
                "enum", "enum", ("c",), (LiteralValue("string", "a"),),
            )
            anti_join = (
                f"with child as (select c as from_field from {M} where {checked}), parent as (select f as to_field from {P})"
                " select from_field from child left join parent on child.from_field = parent.to_field where parent.to_field is null"
            )
            assert read(anti_join, dialect) == Reading("coverage", "coverage", ("c",), referenced="model.p", referenced_columns=("f",))


def test_the_relation_is_matched_as_written_in_the_dialect():
    bigquery = "`proj`.`ds`.`m`"
    sql = f"select c as unique_field from {bigquery} where c is not null qualify row_number() over (partition by c) > 1"
    assert read_test_sql(sql, bigquery, Relations("bigquery", {})) == Reading("unique", "unique", ("c",))
    assert isinstance(read_test_sql(sql, "`proj`.`ds`.`other`", Relations("bigquery", {})), str)


@pytest.mark.parametrize("dialect", ["duckdb", "postgres"])
def test_dbts_own_tests_read_as_their_names_map_them(compiled: Path, dialect: str):
    # The name mapping and the SQL reading agree on every built-in test dbt
    # compiled (dbt-postgres compiles them to the same SQL).
    manifest = load_manifest(compiled / "target" / "manifest.json")
    by_name = {e.unique_id: e for e in expectations(manifest, dialect)}
    relations = Relations(dialect, {r.relation_name: r.unique_id for r in manifest.relations.values() if r.relation_name is not None})
    checked = 0
    for test in manifest.tests.values():
        if test.test_name not in {"unique", "not_null", "accepted_values", "relationships"} or test.compiled_code is None:
            continue
        expectation = by_name[test.unique_id]
        relation = manifest.relations[expectation.node].relation_name
        assert relation is not None
        reading = read_test_sql(test.compiled_code, relation, relations)
        assert isinstance(reading, Reading), (test.name, reading)
        assert (reading.asserted, reading.declared, reading.columns, reading.values, reading.referenced, reading.referenced_columns) == (
            expectation.asserted, expectation.declared, expectation.columns, expectation.values,
            expectation.referenced, expectation.referenced_columns,
        ), test.name
        assert bool(reading.filters) is (test.where is not None and test.where.strip() != "first_name is not null"), test.name
        checked += 1
    assert checked >= 10


_GENERIC_TESTS = {
    "batch_unique": """{% test batch_unique(model, column_name, condition='true') %}
select {{ column_name }} as unique_field
from {{ model }}
where true and {{ column_name }} is not null and {{ condition }}
qualify row_number() over (partition by {{ column_name }}) > 1
{% endtest %}
""",
    "batch_not_null": """{% test batch_not_null(model, column_name, condition='true') %}
select {{ column_name }}
from {{ model }}
where true and {{ column_name }} is null and {{ condition }}
{% endtest %}
""",
    "batch_relationships": """{% test batch_relationships(model, column_name, to, field) %}
with child as (select {{ column_name }} as from_field from {{ model }} where {{ column_name }} is not null),
parent as (select {{ field }} as to_field from {{ to }})
select from_field
from child
left join parent on child.from_field = parent.to_field
where parent.to_field is null
{% endtest %}
""",
    # A near miss: every group fails, so it passes only on an empty table.
    "batch_any_rows": """{% test batch_any_rows(model, column_name) %}
select {{ column_name }} from {{ model }} group by {{ column_name }} having count(*) > 0
{% endtest %}
""",
}


@pytest.fixture(scope="module")
def custom(tmp_path_factory: pytest.TempPathFactory) -> Path:
    project = copy_source(tmp_path_factory.mktemp("custom"))
    generic = project / "tests" / "generic"
    generic.mkdir(parents=True)
    for name, text in _GENERIC_TESTS.items():
        (generic / f"{name}.sql").write_text(text)
    (project / "tests" / "batch_order_id_present.sql").write_text("select order_id from {{ ref('batch') }} where order_id is null\n")
    (project / "models" / "batch.sql").write_text("select order_id, customer_id, status, amount from {{ ref('stg_orders') }}\n")
    (project / "models" / "batch_read.sql").write_text(
        "select order_id, amount from {{ ref('batch') }}\n/**ASSERT NOT NULL(amount)**/\n/**ASSERT UNIQUE(amount)**/\n"
    )
    (project / "models" / "batch.yml").write_text("""version: 2
models:
  - name: batch
    columns:
      - name: order_id
        tests:
          - batch_unique:
              arguments: {condition: "order_id > 0"}
          - batch_any_rows
      - name: customer_id
        tests:
          - batch_relationships:
              arguments: {to: ref('stg_customers'), field: customer_id}
      - name: amount
        tests:
          - batch_not_null
          - batch_unique:
              arguments: {condition: "status = 'placed'"}
""")
    assert dbt(project, "compile"), "dbt compile failed"
    return project


def test_a_projects_own_tests_are_proved_by_what_their_sql_checks(custom: Path):
    report = analyze_project(custom, trust_upstream_tests=True)
    found = {test.name: (test.status, test.reason) for test in report.tests if "batch" in test.name}
    proved = {name for name, (status, _) in found.items() if status is Status.PROVED}
    # order_id renames raw.orders.id, unique and not null by its passing tests;
    # customer_id is stg_orders', whose passing relationships test covers it.
    assert proved == {
        next(name for name in found if name.startswith("batch_unique_batch_order_id")), "batch_order_id_present",
        next(name for name in found if name.startswith("batch_relationships_batch_customer_id")),
    }
    (near_miss,) = [reason for name, (_, reason) in found.items() if name.startswith("batch_any_rows")]
    assert "maps to no Property by its name, and its SQL is not read as one" in near_miss


def test_an_unfiltered_test_declares_its_property_downstream_and_a_filtered_one_nothing(custom: Path):
    outcomes = {
        marker.marker: marker.outcome for marker in analyze_project(custom, trust_upstream_tests=True).markers if marker.model == "batch_read"
    }
    assert outcomes == {"/**ASSERT NOT NULL(amount)**/": Outcome.PROVED, "/**ASSERT UNIQUE(amount)**/": Outcome.UNKNOWN}
    tests = {e.name: e for e in expectations(load_manifest(custom / "target" / "manifest.json"), "duckdb") if "amount" in e.name}
    filtered = next(e for name, e in tests.items() if name.startswith("batch_unique"))
    assert filtered.asserted == "unique" and filtered.not_a_fact == "its SQL checks only the rows where status = 'placed'"


def test_a_projects_relationships_test_reads_as_coverage(custom: Path):
    (found,) = [
        e for e in expectations(load_manifest(custom / "target" / "manifest.json"), "duckdb") if e.name.startswith("batch_relationships")
    ]
    assert (found.asserted, found.declared, found.columns, found.referenced, found.referenced_columns, found.is_fact) == (
        "coverage", "coverage", ("customer_id",), "model.jaffle.stg_customers", ("customer_id",), True,
    )
