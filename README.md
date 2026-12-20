<img src="https://raw.githubusercontent.com/polvoazul/sqlassert/main/docs/site/assets/favicon.svg" width="72" alt="sqlassert logo">

# sqlassert

[![PyPI version](https://img.shields.io/pypi/v/sqlassert)](https://pypi.org/project/sqlassert/)
[![CI](https://github.com/polvoazul/sqlassert/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/polvoazul/sqlassert/actions/workflows/ci.yml)
[![MIT license](https://img.shields.io/badge/license-MIT-blue)](LICENSE)
[![Python 3.13+](https://img.shields.io/badge/python-3.13%2B-blue)](https://pypi.org/project/sqlassert/)

**sqlassert adds asserts and static proofs to your SQL, without touching your data, to catch common mistakes before they ship.**

[![Open the interactive demo showing highlighted SQL and a Possibly Inflated Aggregate finding](docs/assets/sqlassert-demo-preview.png)](https://polvoazul.github.io/sqlassert/demo.html)

[Open the interactive demo](https://polvoazul.github.io/sqlassert/demo.html)

Mark what a query must guarantee (this join never multiplies rows, this column is a key, this `CASE` covers every status) and sqlassert proves it from the SQL and schema alone. A proof holds for *any* data, not just the rows in the table today, and it runs in milliseconds in your test suite or CI, with no warehouse and no connection.

```bash
pip install sqlassert
sqlassert suggest my_query.sql    # what can already be proved, and what looks wrong
```

Using dbt? [`sqlassert-dbt`](https://github.com/polvoazul/sqlassert/tree/main/integrations/dbt#readme) proves your `unique`, `not_null`, `accepted_values` and `relationships` tests from the compiled SQL and **skips the ones that can't fail**, so `dbt build` runs fewer warehouse queries.

_Alpha: the markers (`/**ASSERT ...**/`, `/**DECLARE ...**/`) are the stable contract; the Python API may change. Tested with DuckDB, PostgreSQL, MySQL, Snowflake, BigQuery, Databricks / Spark, Redshift and Trino SQL (see [Dialects](https://polvoazul.github.io/sqlassert/dialects/)); only DuckDB programs are checked by the soundness oracle, and only DuckDB and SQLite are high support: elsewhere some dialect facts are unprobed, so a proof can be wrong._

## Pitfalls it catches

### A join that silently multiplies rows

It works today because every user has one email row. Then someone adds a second one, and every downstream count doubles. Say what the join must do:

```sql
create table users (id integer primary key, email varchar);
create table user_emails (user_id integer, email varchar);

select u.id, e.email
from users u
/**ASSERT MANY TO ONE**/ join user_emails e on e.user_id = u.id;
```

```console
$ sqlassert check join.sql
join.sql:6:1: error unproved-many-to-one-join: /**ASSERT MANY TO ONE**/ is not proved (UNKNOWN)
```

Nothing makes `user_emails.user_id` unique, so the join may fan out, and `--explain` says exactly that: "No known unique set on this relation — user_emails AS e". Add the key (or a `GROUP BY`, `DISTINCT`, or `QUALIFY row_number() = 1`) and it is `PROVED`. From then on, a change that breaks it fails CI rather than corrupting a dashboard.

### Inflated aggregates: sums counted twice

Two one-to-many joins from the same row, then a `sum`: each order is counted once per payment.

```sql
select c.id, sum(o.amount) as ordered, sum(p.amount) as paid
from customers c
join orders o on o.customer_id = c.id
join payments p on p.customer_id = c.id
group by c.id;
```

```console
$ sqlassert suggest revenue.sql
...
hazard  line 9  Root Select  Possibly inflated aggregate  SUM(o.amount) reads rows that JOIN payments AS p may repeat: the join is not proved to repeat rows of only one input, so a value may be counted more than once
hazard  line 9  Root Select  Possibly inflated aggregate  SUM(p.amount) reads rows that JOIN payments AS p may repeat: ...
```

An aggregate over a proved one-to-many join, on the side with one row per key (`sum(c.credit)` over `customers JOIN orders`, an Inflated aggregate), scalar subqueries that can return two rows, and implicit casts in join keys are flagged the same way.

### Joins that do nothing, and LIMITs that pick random rows

```sql
select o.id, u.name
from orders o
left join users u on u.id = o.user_id         -- user_id is NOT NULL REFERENCES users(id)
left join coupons c on c.id = o.coupon_id     -- nothing from coupons is used
order by u.name
limit 10;
```

```console
$ sqlassert suggest orders.sql
rewrite  line 7   LEFT JOIN users AS u    INNER JOIN       every left row matches exactly one right row, so the LEFT JOIN pads nothing: write JOIN
    --- orders.sql
    +++ orders.sql (rewritten)
    @@ -5,5 +5,5 @@
     select o.id, u.name
     from orders o
    -left join users u on u.id = o.user_id         -- user_id is NOT NULL REFERENCES users(id)
    +join users u on u.id = o.user_id         -- user_id is NOT NULL REFERENCES users(id)
     left join coupons c on c.id = o.coupon_id     -- nothing from coupons is used
     order by u.name
rewrite  line 8   LEFT JOIN coupons AS c  Redundant Join   at most one match per row and no column of coupons AS c is used outside its ON: delete the join
    --- orders.sql
    +++ orders.sql (rewritten)
    @@ -6,5 +6,5 @@
     from orders o
     left join users u on u.id = o.user_id         -- user_id is NOT NULL REFERENCES users(id)
    -left join coupons c on c.id = o.coupon_id     -- nothing from coupons is used
    +-- nothing from coupons is used
     order by u.name
     limit 10;
marker   line 7   LEFT JOIN users AS u    Exactly One Join /**ASSERT EXACTLY ONE**/
...
hazard   line 10  Root Select             Arbitrary LIMIT  the ORDER BY does not determine ('id'), so rows tied on it come in an arbitrary order and LIMIT may keep different rows on each run: order by a key as well
```

Every rewrite is backed by a proof that it leaves the result unchanged, row for row, and comes with the exact diff that makes it; comments and markers in the text it replaces are kept. `--annotate` pastes the suggested markers into the file.

### A CASE that forgets the new status

```sql
with o as (
  select * from orders
  /**DECLARE ENUM(status IN ('new', 'paid', 'void', 'refunded'))**/
)
select id,
  /**ASSERT EXHAUSTIVE**/ case status when 'new' then 'open' when 'paid' then 'closed' when 'void' then 'closed' end as state
from o;
```

```console
$ sqlassert check orders.sql --explain
orders.sql:7:3: error unproved-exhaustive: /**ASSERT EXHAUSTIVE**/ is not proved (UNKNOWN)
    #1 UNKNOWN: exhaustive_case — CASE status WHEN 'new' THEN 'open' ...
      #2 UNKNOWN: status may be 'refunded', which no WHEN arm lists
```

Without the marker, `refunded` orders would quietly get a NULL `state`.

### dbt tests that scan the warehouse for nothing

```console
$ sqlassert-dbt build . -- --target prod
Proved statically (a test here can be skipped):
  models/schema.yml  unique_stg_customers_customer_id  (test on stg_customers)
...
```

Proved tests are passed to `dbt build` as `--exclude`, so they never run. See [sqlassert-dbt](https://github.com/polvoazul/sqlassert/tree/main/integrations/dbt#readme).

## What it proves

| Assertion | Marker | Guards against | `DECLARE` form |
|---|---|---|---|
| [Join cardinality](https://polvoazul.github.io/sqlassert/markers/#join-cardinality) | `UNIQUE`, `MANY TO ONE`, `ONE TO MANY`, `ONE TO ONE` before a join | row multiplication | – |
| [Exactly One Join](https://polvoazul.github.io/sqlassert/markers/#exactly-one-join) | `EXACTLY ONE` before a join | rows multiplied *or dropped*; a LEFT JOIN that pads | – |
| [Unique Set](https://polvoazul.github.io/sqlassert/markers/#unique-set-and-non-null-unique-set) | `UNIQUE(cols)`, `NOT NULL UNIQUE(cols)`, `KEY(cols)` | duplicate keys, wrong grain | yes |
| [Not Null](https://polvoazul.github.io/sqlassert/markers/#not-null) | `NOT NULL(cols)` | NULLs from outer joins and nullable sources | yes |
| [Not Null Elements](https://polvoazul.github.io/sqlassert/markers/#not-null-elements) | `NOT NULL ELEMENTS(cols)` | NULLs inside arrays, rows and maps | yes |
| [Foreign Key](https://polvoazul.github.io/sqlassert/markers/#foreign-key) | `FOREIGN KEY(cols) REFERENCES rel(cols)` | orphaned rows | yes |
| [Functional Dependency](https://polvoazul.github.io/sqlassert/markers/#functional-dependency) | `DETERMINES(a -> b)` | a value that should follow from a key but doesn't | yes |
| [Enum](https://polvoazul.github.io/sqlassert/markers/#enum) | `ENUM(col IN (...))` | unexpected values | yes |
| [Exhaustive CASE](https://polvoazul.github.io/sqlassert/markers/#exhaustive-case) | `EXHAUSTIVE` before a `CASE` | a value no `WHEN` arm handles | – |

Every marker is a SQL comment (`/**ASSERT ...**/`), so annotated SQL still runs unchanged on your database.

| Tool | What it does |
|---|---|
| [`analyze(sql)`](https://polvoazul.github.io/sqlassert/python/) | Python API: prove a SQL Program's markers from its `CREATE` statements, in your test suite. |
| [`analyze_database`](https://polvoazul.github.io/sqlassert/python/) | The same, with tables, keys and views read from a live catalog (metadata only, never rows). |
| [`sqlassert check`](https://polvoazul.github.io/sqlassert/cli/#sqlassert-check) | CLI for CI: text, JSON, SARIF and GitHub annotation output, `pyproject.toml` config. |
| [`sqlassert suggest`](https://polvoazul.github.io/sqlassert/cli/#sqlassert-suggest) | Lists provable markers, proved rewrites, and hazards (inflated aggregates, arbitrary LIMIT, ...). |
| [`sqlassert-dbt`](https://github.com/polvoazul/sqlassert/tree/main/integrations/dbt#readme) | Checks a dbt project from its manifest and skips the tests the SQL proves. |

| Dialect | Catalog fetcher | Support |
|---|---|---|
| DuckDB | yes | high, plus the soundness oracle |
| PostgreSQL | yes | low |
| MySQL 8.4+ (strict `sql_mode`) | yes | low |
| Snowflake | yes | low |
| BigQuery | yes | low |
| Databricks / Spark | yes | low |
| Redshift | yes | low |
| Trino | yes (NOT NULL only) | low |

A low-support dialect has dialect facts written from memory and not yet
probed on the engine, so its analysis can contain mistakes: a PROVED
assertion there can be wrong. A dialect with no such fact is high support
(DuckDB, SQLite); see [Support levels](https://github.com/polvoazul/sqlassert/blob/main/docs/dialects.md#support-levels).

Every declared key, foreign key and CHECK is trusted, whether or not the engine enforces it: Snowflake, BigQuery, Databricks and Redshift keys prove what they state (see [Dialects](https://polvoazul.github.io/sqlassert/dialects/)).

## Documentation

The full reference is at **[polvoazul.github.io/sqlassert](https://polvoazul.github.io/sqlassert/)**:

- [Quickstart](https://polvoazul.github.io/sqlassert/quickstart/): install, a first marker, `check` and `suggest`.
- [Markers](https://polvoazul.github.io/sqlassert/markers/): every `ASSERT` and `DECLARE`, what proves it, and what it guards against.
- [CLI](https://polvoazul.github.io/sqlassert/cli/): `check` for CI (exit codes, output formats, configuration), `suggest`, rewrites and hazards.
- [Python API](https://polvoazul.github.io/sqlassert/python/): `analyze`, `analyze_database` and catalog fetchers.
- [For dbt users](https://polvoazul.github.io/sqlassert/dbt/): `sqlassert-dbt check`, `build` and `suggest`.
- [Dialects](https://polvoazul.github.io/sqlassert/dialects/): what each engine is assumed to do.
- [Diagnostic codes](https://polvoazul.github.io/sqlassert/codes/): what each code means and how to fix it.
- [How proofs work](https://polvoazul.github.io/sqlassert/proofs/): proofs, not data checks.

## Roadmap

Open work is tracked as one file per issue in [`docs/issues/`](https://github.com/polvoazul/sqlassert/blob/main/docs/issues/list.md).

## Citation

If you use sqlassert in published research, please cite the version you used.
See [CITATION.cff](CITATION.cff) for citation details.
