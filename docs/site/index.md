# sqlassert

**sqlassert adds asserts and static proofs to your SQL, without touching your data, to catch common mistakes before they ship.**

Mark what a query must guarantee (this join never multiplies rows, this
column is a key, this `CASE` covers every status) and sqlassert proves it
from the SQL and schema alone. A proof holds for *any* data, not just the rows
in the table today, and it runs in milliseconds in your test suite or CI, with
no warehouse and no connection.

```bash
pip install sqlassert
sqlassert suggest my_query.sql    # what can already be proved, and what looks wrong
```

[Try the interactive demo](https://polvoazul.github.io/sqlassert/demo.html) ·
[Quickstart](quickstart.md) ·
[GitHub](https://github.com/polvoazul/sqlassert)

!!! note "Alpha"
    The markers (`/**ASSERT ...**/`, `/**DECLARE ...**/`) are the stable
    contract; the Python API may change. Only DuckDB and SQLite are high
    support: elsewhere some [dialect facts](dialects.md) are unprobed, so a
    proof can be wrong.

## What it proves

| Assertion | Marker | Guards against |
|---|---|---|
| [Join cardinality](markers.md#join-cardinality) | `UNIQUE`, `MANY TO ONE`, `ONE TO MANY`, `ONE TO ONE` before a join | row multiplication |
| [Exactly One Join](markers.md#exactly-one-join) | `EXACTLY ONE` before a join | rows multiplied *or dropped*; a LEFT JOIN that pads |
| [Unique Set](markers.md#unique-set-and-non-null-unique-set) | `UNIQUE(cols)`, `NOT NULL UNIQUE(cols)`, `PRIMARY KEY(cols)` | duplicate keys, wrong grain |
| [Not Null](markers.md#not-null) | `NOT NULL(cols)` | NULLs from outer joins and nullable sources |
| [Not Null Elements](markers.md#not-null-elements) | `NOT NULL ELEMENTS(cols)` | NULLs inside arrays, rows and maps |
| [Foreign Key](markers.md#foreign-key) | `FOREIGN KEY(cols) REFERENCES rel(cols)` | orphaned rows |
| [Functional Dependency](markers.md#functional-dependency) | `DETERMINES(a -> b)` | a value that should follow from a key but doesn't |
| [Enum](markers.md#enum) | `ENUM(col IN (...))` | unexpected values |
| [Exhaustive CASE](markers.md#exhaustive-case) | `EXHAUSTIVE` before a `CASE` | a value no `WHEN` arm handles |

## Tools

| Tool | What it does |
|---|---|
| [`analyze(sql)`](python.md) | Python API: prove a SQL Program's markers from its `CREATE` statements, in your test suite. |
| [`analyze_database`](python.md) | The same, with tables, keys and views read from a live catalog (metadata only, never rows). |
| [`sqlassert check`](cli.md#sqlassert-check) | CLI for CI: text, JSON, SARIF and GitHub annotation output, `pyproject.toml` config. |
| [`sqlassert suggest`](cli.md#sqlassert-suggest) | Lists provable markers, proved rewrites, and hazards (fan traps, chasm traps, arbitrary LIMIT, ...). |
| [`sqlassert-dbt`](dbt.md) | Checks a dbt project from its manifest and skips the tests the SQL proves. |
