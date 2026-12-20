"""A data test read as the Property its compiled SQL checks (issue 82): the
shapes read, the near misses that must not be, and a project's own generic
and singular tests through `dbt compile`."""

from __future__ import annotations

from pathlib import Path

import pytest

from sqlassert_dbt import Status, analyze_project
from sqlassert_dbt.expectations import expectations
from sqlassert_dbt.manifest import load_manifest
from sqlassert_dbt.test_sql import Reading, read_test_sql
from sqlassert.ir.model import LiteralValue
from sqlassert.reporting import Outcome
from dbt_runs import copy_source, dbt

M = '"db"."main"."m"'


def read(sql: str, dialect: str = "duckdb") -> Reading | str:
    return read_test_sql(sql, M, dialect)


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
])
def test_a_shape_is_read_as_its_property(sql, expected):
    assert read(sql) == expected


@pytest.mark.parametrize("sql", [
    # Thresholds that are not "more than one row".
    f"select c from {M} group by c having count(*) > 0",
    f"select c from {M} group by c having count(*) > 2",
    f"select c from {M} group by c having count(*) >= 1",
    f"select c from {M} group by c having count(c) > 1",
    f"select c from {M} group by c having count(distinct d) > 1",
    f"select c from {M} group by c having count(*) > 1 or true",
    f"select c from {M} qualify row_number() over (partition by c) > 0",
    f"select c from {M} qualify rank() over (partition by c) > 1",
    f"select c from {M} qualify row_number() over (order by c) > 1",
    f"select c from {M} qualify row_number() over (partition by c) > 1 or d = 1",
    # Checks other than the shapes'.
    f"select c from {M} where c is not null",
    f"select c from {M} where c in ('a')",
    f"select c from {M} where not (c is null)",
    f"select c from {M} where c is null or d = 1",
    f"select c from {M} where lower(c) is null",
    f"select c from {M} where c is null and d is null",
    f"select c from {M} where c not in ('a', null)",
    f"select c from {M} where c not in (select c from {M})",
    f"select c from {M} where c not in (d)",
    # One row even of no rows, rows added, or another relation read.
    f"select count(*) from {M} where c is null",
    f"select max(c) from {M} where c is null",
    f"select c from {M} where c is null union all select 1",
    f"select c from {M} join \"db\".\"main\".\"o\" on true group by c having count(*) > 1",
    f"select c from {M} cross join unnest([1, 2]) group by c having count(*) > 1",
    f"select c from \"db\".\"main\".\"other\" where c is null",
    f"select c from \"db\".\"other\".\"m\" where c is null",
    f"select c from {M} where o.c is null",
    # Uniqueness over groups, not rows.
    f"with g as (select c from {M} group by c) select c from g group by c having count(*) > 1",
    f"with g as (select distinct c from {M}) select c from g group by c having count(*) > 1",
    # A name that may be an alias of something else.
    f"select coalesce(c, d) as c from {M} where c is null",
    f"select d as c from {M} where c is null",
    f"select d as c from {M} group by c having count(*) > 1",
    f"with t as (select d as c, c as e from {M}) select c from t where e is null and c is null",
    f"with t as (select d + 1 as c from {M}) select c from t where c is null",
    # Narrowing or reshaping a query of failing rows.
    f"with v as (select c from {M} group by c having count(*) > 1) select * from v where c > 1",
    f"with v as (select c from {M} group by c having count(*) > 1) select count(*) from v",
    f"select c from {M} where c is null limit 10",
    f"with recursive t as (select c from {M}) select c from t where c is null",
    "select 1",
    "not sql at all (",
])
def test_a_near_miss_is_not_read(sql):
    assert isinstance(read(sql), str)


def test_the_relation_is_matched_as_written_in_the_dialect():
    bigquery = "`proj`.`ds`.`m`"
    sql = f"select c as unique_field from {bigquery} where c is not null qualify row_number() over (partition by c) > 1"
    assert read_test_sql(sql, bigquery, "bigquery") == Reading("unique", "unique", ("c",))
    assert isinstance(read_test_sql(sql, "`proj`.`ds`.`other`", "bigquery"), str)


def test_dbts_own_tests_read_as_their_names_map_them(compiled: Path):
    # The name mapping and the SQL reading agree on every built-in test dbt compiled.
    manifest = load_manifest(compiled / "target" / "manifest.json")
    by_name = {e.unique_id: e for e in expectations(manifest, "duckdb")}
    checked = 0
    for test in manifest.tests.values():
        if test.test_name not in {"unique", "not_null", "accepted_values"} or test.compiled_code is None:
            continue
        expectation = by_name[test.unique_id]
        relation = manifest.relations[expectation.node].relation_name
        assert relation is not None
        reading = read_test_sql(test.compiled_code, relation, "duckdb")
        assert isinstance(reading, Reading), (test.name, reading)
        assert (reading.asserted, reading.declared, reading.columns, reading.values) == (
            expectation.asserted, expectation.declared, expectation.columns, expectation.values,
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
    (project / "models" / "batch.sql").write_text("select order_id, status, amount from {{ ref('stg_orders') }}\n")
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
    # order_id renames raw.orders.id, unique and not null by its passing tests.
    assert proved == {
        next(name for name in found if name.startswith("batch_unique_batch_order_id")), "batch_order_id_present",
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
