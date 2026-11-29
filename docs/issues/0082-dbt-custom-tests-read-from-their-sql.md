# 82. dbt: read what a custom generic test checks from its SQL

- **State:** open
- **Priority:** P3 (open): Projects wrap the built-in tests in their own generic tests, which today map to no Property. In stellar-dbt-public about 909 of 1,224 tests are such wrappers (`incremental_not_null`, `incremental_unique`, `incremental_unique_combination_of_columns`, `incremental_accepted_values`).
- **Theme:** integrations
- **Labels:** dbt, integrations
- **Created:** 2026-11-28
- **Source:** M11 public dbt audits
- **Related:** [57. dbt: incremental models](0057-dbt-incremental-models.md)

The plugin maps a test to a Property by its name: dbt's four generic tests,
`dbt_utils.unique_combination_of_columns` and the `dbt_expectations` tests
equal to them (`sqlassert_dbt/expectations.py`). A project's own generic
test, for example stellar's
[`incremental_unique`](https://github.com/stellar/stellar-dbt-public/blob/5f920e233ce5096b6e92c489113c6e5c99132d41/tests/generic/incremental_unique.sql)
(`unique` over one batch window and an optional `condition`), is reported
"maps to no Property", though its compiled SQL says plainly what it checks.

## Idea

A data test is a query that returns failing rows. Read the Property from the
test's compiled SQL, not its name, by recognizing exact shapes over the
tested model:

- `select c ... from m where c is not null [and F] qualify row_number() over (partition by c) > 1`,
  or `group by c having count(*) > 1`: unique on `c` (columns for several).
- `select ... from m where c is null [and F]`: not null on `c`.
- `where c not in (v1, ...)` / `c is not null and c not in (...)`: accepted values.

An extra filter `F` only narrows the rows checked, so such a test is proved
by the full Property (it is skippable) but declares nothing downstream, as a
test with a `where:` config today. A test with no filter could also be a
Property Declaration.

## Open questions

- How strict the shape match must be to stay sound (a CTE, a `select *`, a
  join to another relation, `limit`, `having count(*) > 0`). Accept only exact
  shapes; everything else maps to no Property, as now.
- Whether to run it on every test (built-in ones included, replacing the
  name mapping) or only on tests no name maps.
- `flags.FULL_REFRESH` and `var()` branches in the test macro: the compiled
  SQL holds one rendering; with dbt now a runtime dependency of the plugin,
  compiling the other is possible.
