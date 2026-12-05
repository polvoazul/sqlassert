# Auditing a new public base

A working log for adding a public repository to the vendor audit
(`scripts/audit.py`, see "Vendor repository audit" in `README.md`) and
determining its base-table facts. Add what you learn each time; the point is
that the next repository takes minutes, not hours.

## Checklist

1. **Find the dbt project.** `find vendor/<repo> -name dbt_project.yml -not -path '*/dbt_packages/*'`.
   No `profile:` key means a package (see "Packages" below).
2. **Configure.** In `pvt/public_repos_audit/vendor_config.yaml`, add
   `audit: {<project path>: {adapter: ...}}` under the repository. Pick the
   adapter the project targets (`duckdb`, `snowflake`, `bigquery`,
   `postgres`); the dialect sqlassert reads follows it.
3. **Compile.** `python scripts/audit.py <repo>`. On failure read
   `tmp/vendor-facts/compile/<repo>/<project>/compile.log` (search for
   `Error in model`). Fix with settings, never by editing the clone. Common
   causes are below.
4. **Read the baseline.** `tmp/vendor-facts/analyze/<repo>/<project>.json`
   (`data.tests`, `data.base_tables`, `data.joins.by_unknown_reason`,
   `data.problems`). Record it in the repo's `NOTES.md` before adding facts.
5. **Base facts.** Follow `pvt/public_repos_audit/README.md`; write
   `pvt/public_repos_audit/<repo>/base_facts.yaml` and `NOTES.md`; rerun and
   record the after.
6. **Findings.** Read the UNKNOWN joins that remain; confirmed bugs go to
   `pvt/public_repos_audit/findings.yaml`.

## Compile failures and their fixes

| Symptom in `compile.log` | Cause | Fix |
| --- | --- | --- |
| `Env var required but not provided: 'X'` | `env_var('X')` without a default in `dbt_project.yml` or a source | `env: {X: placeholder}` on the target |
| `Required var 'x' not found` | project or analysis needs a var | `compile_args: [--vars, '{x: ...}']`, or exclude analyses: `compile_args: [--exclude, 'resource_type:analysis']` |
| `'NoneType' object cannot be interpreted as an integer` | a package var unset (e.g. `range(var(...))`) | compile the package's integration-test project, which sets its vars (see "Packages") |
| `connection never acquired for thread` | a model needs the warehouse at compile time (`adapter.get_columns_in_relation`, `run_query`, `dbt_utils.star`, `get_relations_by_pattern`) | exclude that model: `compile_args: [--exclude, <model>]`; for a package whose models read source columns, seed its integration data (`seed: true`) |
| `memory.information_schema.tables` does not exist (DuckDB) | `dbt_utils.get_relations_by_pattern` against current DuckDB | exclude the model |
| `This version of dbt is not supported with the 'x' package` | `require-dbt-version` pins an older dbt | not fixed yet; we model current releases only |
| snapshot `depends on a node named 'x' which was not found` | the public copy has no `models/` directory | not auditable; record and move on |

Before excluding a model, grep for compile-time queries in one go:

```bash
grep -rlE "get_columns_in_relation|run_query|dbt_utils\.star|get_column_values|union_relations|get_relations_by" vendor/<repo>/models vendor/<repo>/macros
```

### How offline compiles work

No compile reaches a database. DuckDB compiles against an empty in-memory
database (or `audit.duckdb` with `seed: true`). Other adapters compile with
`--no-introspect --no-populate-cache` through `scripts/dbt_offline.py`,
which answers every relation lookup with "does not exist" so
`is_incremental()` compiles the first-build branch. Column lookups and
queries still fail, deliberately: an invented column list (all-NULL
columns, say) could prove a test that the real data fails.

## Check the compiled SQL is real

After the first compile, open a few compiled staging models
(`tmp/vendor-facts/compile/<repo>/<project>/target/compiled/`). A
`select cast(null as ...) ... limit 0` placeholder, or a column list of
`cast(null as ...)`, means the compile saw an empty or wrong database and
every number on top of it is meaningless, or worse, falsely proved (a
NULL key joins nothing, so it "proves" at most one match). Scan all
projects at once:

```bash
grep -rlicE "limit 0|_dbt_source_relation|cast\(null as" tmp/vendor-facts/compile/*/*/target/compiled
```

## Packages

A dbt package (no `profile:`; Fivetran, `dbt-ga4`) leaves its vars unset
and its sources unpointed. Compile its integration-test project instead and
count the package's own models with `package`:

```yaml
integration_tests: {seed: true, package: stripe}
```

`seed: true` runs `dbt seed` into `audit.duckdb` first, so models that read
their sources' columns at compile time see the integration data's columns.
Only for DuckDB-compilable packages. Fivetran packages need more:

```yaml
integration_tests:
  seed: true
  package: stripe
  run: [stripe.staging.tmp]        # build the *_tmp views fill_staging_columns introspects
  compile_args: [--vars, '{stripe_schema: main, stripe__using_subscription_history: true, stripe__using_price: true}']
```

- Point the package's `<pkg>_schema` var at `main`, where the seeds land.
- `run` builds the selected models into the seeded database before compiling.
- Vars that default to `does_table_exist()` resolve differently at parse
  and compile time (lineage names one table, the SQL reads another); pin
  them to their documented defaults.
- Columns the synthetic seeds lack compile as `cast(null as ...)`, and a
  join on a NULL key looks proved. Add the missing columns, empty, to the
  seed CSVs (diff the compiled `cast(null as ...) as <col>` list against
  each CSV header) and keep the change as a patch next to the repo's facts.
  A column the macro names wrongly stays NULL: that is a package bug.
- Fivetran publishes each connector's ERD with types and primary keys at
  `fivetran.com/docs/connectors/applications/<x>/connector-schema.md`; key
  facts by source id, and skip keys on history-mode tables.

## Triage before gathering facts

Spend ten minutes finding out what actually blocks proofs; facts are often
not it.

- List the unproved tests' explanations (`data.test_outcomes`) and the
  UNKNOWN reasons (`data.joins.by_unknown_reason`). NOT NULL on vendor
  system views, or tests over sums, will not move with types alone.
- Check `manifest.sources` and seeds first. Zero base tables can be right:
  a synthetic-data project (`generate_series`, `random()` macros) has
  nothing to determine; record `tables: {}` and go to joins and findings.
- If the first consumer of a source is an incremental model whose Jinja
  opens with `{% set %}`/`{% for %}` before `config()`, it stays opaque and
  everything downstream with it: base facts will not move the numbers.
- Grep for `except (` / `replace (`: `SELECT * EXCEPT` downstream keeps
  star UNKNOWNs even over typed sources.
- When most tests "map to no Property", look for custom wrappers
  (`incremental_not_null` and friends) first: they are the biggest lever on
  eligible tests, and an audit feature, not a fact.
- A what-if is cheap: patch a scratch copy of the manifest or YAML and call
  `vendor_dbt_analysis.analyze_project` directly, before polishing facts.

## Base facts: where to look first

- Fivetran packages document every source table and column in their
  `models/staging/src_*.yml` and `docs/`; the integration seeds give types
  via `+column_types` in `integration_tests/dbt_project.yml`.
- Snowflake `ACCOUNT_USAGE` / `ORGANIZATION_USAGE` views: Snowflake's
  reference documents every column and type.
- GA4 BigQuery export: Google documents the `events_*` schema.
- Public BigQuery datasets: `bq show --schema` or the dataset's docs page
  (metadata only, no query cost). GA4: `bigquery-public-data.ga4_obfuscated_sample_ecommerce`
  gives real column order, but obfuscation corrupts its types; take types
  from Google's doc and add fields the package reads that the doc omits.
- Vendor data dictionaries with "Natural key / Data type / Required" tables
  (Stellar Hubble) parse into types, keys and NOT NULL in minutes. Check
  documented keys against the repo's own dedup CTEs, which can refute them.
- Snowflake docs: regex the raw HTML Columns table; a summarizing fetch can
  paraphrase names. The docs give types, never keys or nullability.
- Shapefiles (TIGER etc.): read the zip's central directory, then
  range-fetch only the `.dbf` entry for field names, types and rows.
- Seeds with `config.column_types` already declare types; profile only keys
  and NULLs from the CSV.

Loader conventions worth knowing:

- pandas `to_sql`: object→TEXT, float64→DOUBLE PRECISION, int64→BIGINT, an
  all-NULL first batch→TEXT.
- Snowflake `write_pandas`: identifiers keep their case; types from
  `INFER_SCHEMA` on Parquet (str→VARCHAR, float→FLOAT, int→NUMBER(38,0)).
- API calls made without a field list load that API's default fields as of
  the load date; compare against the columns the models read.
- Scraper-loaded tables (`pd.read_html`, ad hoc JSON): types follow the
  data and endpoints rot. Skip them early.
- BigQuery RECORD columns show up as `parent.child` in the manifest:
  collapse them into one STRUCT of documented fields.
- `*_target`/`*_source` tables of custom snapshot materializations are the
  model's own output, not base tables.
- Views over versioned tables (`*_v2`): read the PR that introduced them.

## Finding bugs after the rerun

Typing sources turns opaque UNKNOWNs into `no-unique-set` ones; that is
where real bugs show. Read every remaining cascade join. Patterns that paid
off: cube/slice joins on the dimension name but not its value (confirm with
3-row DuckDB tables and the compiled SQL), joins `USING (id)` where the
grain is `(id, period)`, per-column `max_by`/`any_value` dedup that mixes
rows on ties, `count(distinct x)` inside a group that already fixes `x`.

## Log

### 2026-11-28: cagov, SOMA, dbt_stripe, dbt-ga4, stellar, CountMoney

- The repo venv lacked `dbt-snowflake`, `dbt-bigquery`, `dbt-postgres` and
  `markdown-it-py`; installed (`uv pip install` into `.venv`). The earlier
  Snowflake failures (GitLab, Mattermost) were env vars, not the adapter.
- Added `bigquery` and `postgres` placeholder profiles, `scripts/dbt_offline.py`,
  and the `seed`/`package` target settings, and a placeholder profile for
  projects without `profile:`.
- cagov (Snowflake) compiled as is.
- SOMA: two models union tables found by `get_relations_by_pattern`; excluded.
- stellar (BigQuery): excluded `package:dbt_project_evaluator` and
  `config_settings_snapshot` (column introspection).
- dbt-ga4: integration project, analyses excluded.
- dbt_stripe: integration project with `seed: true`.
- dagster-open-platform: the public repo has no `models/`; not auditable.
- filecoin-data-portal: not dbt. Its own asset format (`-- asset.depends`,
  `-- asset.not_null`, `-- asset.unique` headers over DuckDB SQL) maps well
  onto sqlassert but the audit has no non-dbt path yet.
- Base facts (one agent per repo, about ten minutes each):
  stellar 3→14 tests, 20/28 tables typed; CountMoney 0→18 of 41 joins
  proved; cagov 14/17 typed, tests unchanged (NOT NULL on Snowflake system
  views); dbt-ga4 4/4 typed, tests unchanged (opaque incremental base
  model, `* EXCEPT`); SOMA has no base tables (synthetic data).
- Bugs found: SOMA growth-accounting cubes join without `slice_value`
  (27x rows); CountMoney quarterly joins on `stock_code` alone; dbt-ga4
  `distinct_client_keys` counts sessions; cagov tie-dependent `max_by` dedup.
- Audit fix: a package's seed is checked under `dbt_packages/<package>`.
- dbt_stripe: the first compile analyzed empty placeholders (wrong schema
  var, unbuilt `*_tmp` views); with `run` and pinned vars it proves 15/15
  tests, 23/23 base tables typed. Finding: line items repeat per partial
  refund in `stripe__line_item_enhanced`.

### 2026-12-05: spellbook (solana subproject)

- Five dbt projects under `dbt_subprojects/`; sampled `solana` (264 models,
  555 tests). Installed `dbt-trino` 1.12.0 (the repo pins <1.11; we model
  current releases) and added a `trino` offline profile. Compiled as is.
- Spellbook overrides `source()` to put every source in `delta_prod` on
  Trino, while the manifest's sources kept the profile's `offline`, so base
  facts never met the SQL. The target's `database` now sets the offline
  profile's database for every adapter, not only DuckDB.
- The 67 compiled files with `cast(null as ...)` are spellbook's own union
  padding, not placeholders.
- Baseline 11/461 eligible tests proved; base facts on the 9 most-read
  sources (Dune data catalog) move joins (396 → 388 UNKNOWN), not tests.
- What blocks: 129/264 models are opaque incremental (`{% set x = '...' %}`
  or `{{ incremental_predicate(...) }}` before the SQL), about 128 decoded
  `*_call_*` tables with no schema, and unqualified columns over tables
  without a full column list.
- Two risks found (prices joined by symbol; currency by `contains()` over
  account arguments), unverified without the warehouse.

## Open problems

- Excluded models (`--exclude`) still show as `dbt-unanalyzed-model`.
- Seeds' `config.column_types` are not read as declared types.
- Custom test wrappers (`incremental_not_null`, ...) map to no Property;
  stellar has about 770 of them.
- An empty DuckDB at compile time makes `fill_staging_columns`-style macros
  emit NULL columns. Better: create the base tables empty from
  `base_facts.yaml` `column_types` before compiling, so introspection sees
  the documented columns.
- SOMA's two pattern-union models need a pre-run and a macro override.
- No non-dbt path (filecoin-data-portal's asset SQL); dagster-open-platform
  ships no models.
- Dune decoded tables (`*_call_*`) have no schema anywhere in spellbook; a
  generator over Dune's decoding convention could type their `call_*`
  columns.
- Trino builtins missing from the function table: `try`, `transform_values`,
  `filter`, `any_match`, `from_base64`, `json_parse`.
- sqlassert gaps seen across repos: casts to the same or a wider type drop
  keys; `SELECT * EXCEPT`; set-returning functions in the select list
  (`unnest(generate_series())`); result types for common functions
  (`floor`, `round`, `concat`, `now`, `date`, `timestamp`, `date_add`,
  `st_intersects`, ...); false `ambiguous-duplicate-column` from STRUCT
  fields under `*`; the other `is_incremental()` branch is not rendered when
  Jinja precedes `config()`.

