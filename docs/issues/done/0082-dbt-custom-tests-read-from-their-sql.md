# 82. dbt: read what a custom generic test checks from its SQL

- **State:** done (2026-12-20)
- **Priority:** P3 (open): Projects wrap the built-in tests in their own generic tests, which today map to no Property. In stellar-dbt-public about 909 of 1,224 tests are such wrappers (`incremental_not_null`, `incremental_unique`, `incremental_unique_combination_of_columns`, `incremental_accepted_values`).
- **Theme:** integrations
- **Labels:** dbt, integrations
- **Created:** 2026-11-28
- **Source:** M11 public dbt audits
- **Related:** [57. dbt: incremental models](../0057-dbt-incremental-models.md)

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

## Alternative idea: prove the test query empty

A data test passes exactly when its query returns no rows. Instead of
matching shapes, prove that the compiled test query is empty, whatever the
test is called or how it is written. A query is empty when its filter is
never TRUE on any row, and each fact sqlassert has rules out one kind of
filter:

| Filter in the test | Never TRUE when | Covers |
|---|---|---|
| `c is null` | `c` is Not Null | `not_null`, `incremental_not_null` |
| `c not in (v1, ...)` | `c`'s Enumerated Domain is within `{v1, ...}` | `accepted_values` |
| `count(*) > 1` per group of `k` | `k` is a Unique Set: every group has one row | `unique`, `unique_combination_of_columns` |
| `row_number() over (partition by k) > 1` | same: `row_number()` is always 1 | `incremental_unique` |

The rest composes: `false AND F` is false whatever `F` is (unknown
functions included; WHERE keeps only TRUE rows), and filtering, projecting
or joining an empty relation is empty, as is a union of empty ones. "At most
one row per `k`" is the Unique Set itself; other row bounds (at most one row
overall) fit the same model if a test needs them.

Tradeoffs against shape matching:

- **+ One mechanism for every test:** built-in, package, custom and singular
  tests alike. dbt's own `unique` compiles to `group by col having count(*) > 1`,
  so the name mapping could go for proving.
- **+ Sound by construction:** it proves what the SQL does through the same
  rules as everything else, no reading of intent; a near-miss shape just
  stays unproved instead of needing a careful matcher.
- **+ Composes:** extra filters, CTEs, joins to other relations and `select *`
  are handled by the general rules, not enumerated.
- **− New analysis:** a relation Property (Empty) and predicates that are
  never TRUE from facts (contradiction), which sqlassert does not have.
  Larger than a matcher.
- **− Windows:** the `row_number()` case needs window functions, which are
  in #42 (not planned) and #73 (QUALIFY, undecided). Only
  `row_number() over (partition by k)` with `k` unique (always 1) is needed.
- **− Proving only, not declaring:** "this test passed" as a fact for
  downstream models still needs to know which Property it states, so
  declarations keep the name mapping (a filtered test declares nothing
  anyway). Reading facts back out of "this query is empty" is much harder.
- **− Explanations:** an UNKNOWN must say which row could survive (which
  fact was missing), not just "not empty", to stay as useful as today's
  "its Property is not proved".
- **− Cost:** every test becomes a program to lower and analyze, not a
  lookup; with thousands of tests per project (1,224 in stellar), it adds
  to analysis time (#79).

## Open questions

- How strict the shape match must be to stay sound (a CTE, a `select *`, a
  join to another relation, `limit`, `having count(*) > 0`). Accept only exact
  shapes; everything else maps to no Property, as now.
- Whether to run it on every test (built-in ones included, replacing the
  name mapping) or only on tests no name maps.
- `flags.FULL_REFRESH` and `var()` branches in the test macro: the compiled
  SQL holds one rendering; with dbt now a runtime dependency of the plugin,
  compiling the other is possible.

## Resolution

Shape matching, on tests no name maps (a project's own generic tests and
singular tests); dbt's and the packages' tests keep the name mapping, which
also gives their declarations. `sqlassert_dbt/test_sql.py` parses the
compiled SQL with SQLGlot in the analyzed dialect and reads it bottom up:
the tested relation (matched as dbt wrote its `relation_name`), through
CTEs and derived tables that only project or filter it (or group it, under
the filter shapes), to one of `c is null`, `c not in (literals)`,
`group by k having count(*) > 1` or `qualify row_number() over (partition
by k) > 1` (or `rn > 1` over a query that outputs that row number), or
dbt's `relationships` anti-join (child `left join` an unfiltered parent,
keeping `parent.f is null`, the child filtered `c is not null`): Referential
Coverage. Optionally behind `select * from` a CTE. A CTE sees only the CTEs
before it, and names (CTEs, aliases) compare as the dialect normalizes them,
so a quoted name is not matched by another case. Every other conjunct of
a WHERE is a filter: the test is proved by the Property but declares
nothing (`c is not null` aside where the shape ignores NULL `c`). Anything
else is refused with its reason, which the report shows: a clause not
listed (joins, DISTINCT, LIMIT, ...), an aggregate of an ungrouped query,
a column behind an expression or behind an alias that names another one,
another relation, a threshold other than `> 1`.

Why not the alternative (prove the query empty): it needs an Empty relation
Property, contradiction from facts, and window lowering, and still the name
mapping for declarations; the shapes cover every wrapper found (stellar's
four `incremental_*` tests) at a fraction of the code. A test that dbt's own
`unique`, `not_null` and `accepted_values` compile to reads to the same
Property as their names map (checked in the tests), so the two stay in step.

`flags.FULL_REFRESH` and `var()` branches: the compiled SQL is one
rendering; both of stellar's renderings read to the same Property, with or
without the batch filter, so the other is not compiled.
