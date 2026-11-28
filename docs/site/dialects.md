# Dialects

| Dialect | Key constraints | Catalog fetcher | Support |
|---|---|---|---|
| DuckDB | enforced | yes | high, plus the soundness oracle |
| PostgreSQL | enforced | yes | low |
| MySQL 8.4+ (strict `sql_mode`) | enforced | yes | low |
| Snowflake | unenforced, `RELY` | yes | low |
| BigQuery | unenforced | yes | low |
| Databricks / Spark | unenforced, `RELY` | yes | low |
| Redshift | unenforced | yes | low |
| Trino | none | yes (NOT NULL only) | low |

A low-support dialect has dialect facts written from memory and not yet
probed on the engine, so its analysis can contain mistakes: a PROVED
assertion there can be wrong. A dialect with no such fact is high support
(DuckDB, SQLite); see [Support levels](https://github.com/polvoazul/sqlassert/blob/main/docs/dialects.md#support-levels).

Unenforced keys are trusted as declarations by default; `trust_unenforced_keys=False` keeps only those marked `RELY` (see [Dialects](dialects.md)).



Pass `dialect=` (a SQLGlot dialect name) to `analyze`, `analyze_database` and
`suggest`. What the analysis assumes of each dialect is in
`sqlassert/dialects.py`, argued in [docs/dialects.md](https://github.com/polvoazul/sqlassert/blob/main/docs/dialects.md):

- **Keys.** DuckDB, PostgreSQL and MySQL enforce primary, unique and foreign
  keys. Snowflake, BigQuery, Databricks / Spark, Redshift and Trino (which has
  no key constraints) do not, so a key
  there is not Knowledge: it becomes a Property Declaration, since
  `trust_unenforced_keys` is on by default. With `trust_unenforced_keys=False`
  only one marked `RELY` (Snowflake, Databricks / Spark) does, and any other is
  ignored with an `unenforced-constraint` warning. The same holds for a PostgreSQL foreign key added `NOT VALID`, any constraint
  declared `NOT ENFORCED` or `DEFERRABLE`, a MySQL column-level `REFERENCES`
  (ignored before MySQL 9.0), a foreign key of a MySQL table whose `ENGINE`
  does not enforce them, and SQLite foreign keys.
- **CHECK constraints.** `CHECK (col IN ('a', 'b'))` and `CHECK (col = v)`,
  over literals and joined by AND, state col's Enumerated Domain, as ENUM
  does (NULL passes a CHECK, and is outside every domain). They are trusted
  like keys: Knowledge where the database checks them, a Property
  Declaration under `trust_unenforced_keys` in Snowflake, BigQuery,
  Redshift, Trino and Hive (Databricks / Spark enforce a Delta table's
  CHECKs, though not its keys). Any other CHECK is ignored
  with an `ignored-check-constraint` warning. A CHECK read from a catalog
  means the same, in the form the engine stores it (PostgreSQL's
  `col = ANY (ARRAY[...])`, casts that keep a literal's value).
- **Text.** `VARCHAR` and `TEXT` are taken to compare by identity in
  DuckDB, PostgreSQL and Trino, whose shipped default collation is binary
  (Trino has no collations); a setting that changes it (DuckDB's
  `SET default_collation`) is out of scope. MySQL's default collations ignore case, and the warehouses are
  not yet certified, so their text is not. sqlassert supports each dialect's
  default collation only: a `COLLATE` is opaque and warns
  `unsupported-construct`, and a column declared with one is untyped.
- **Zoned timestamps.** A TIMESTAMP WITH TIME ZONE compares by identity where
  it holds an instant only (DuckDB, PostgreSQL, MySQL, BigQuery, Spark,
  Redshift). Trino and Snowflake keep the zone it was given, so equal instants
  cast to different text: there it does not, and comparing a `CAST` of one
  warns (`zoned-timestamp-cast`).
- **NULL.** Arithmetic and CAST are taken never to return NULL for non-null
  operands only where they raise instead (DuckDB, PostgreSQL, BigQuery,
  Redshift, Trino, and Spark and Databricks under ANSI mode, their default);
  division likewise in PostgreSQL, Snowflake, BigQuery, Redshift, Trino and
  Databricks. Spark and Hive may return NULL even from a comparison (a failed
  implicit cast). Each engine is modelled at its latest release under its
  default settings (ADR 0006). MySQL is modelled
  under its default strict `sql_mode`, in 8.4 and later: a comparison of
  non-null operands is non-null, arithmetic is not taken as checked. A CAST from JSON may be NULL everywhere (JSON `null`). `||` and
  `concat()` follow each dialect's NULL handling.
- **MySQL `||`** is OR, as under the default `sql_mode` (no `PIPES_AS_CONCAT`).
- **Casts.** A `CAST` keeps a key, and binds a join key, wherever it keeps
  different values different: into a wider integer or decimal, into text
  from an integer, decimal, boolean or date, a DATE into a timestamp, the
  same type (`CAST(id AS TEXT)` over a text key). A narrowing cast, text
  into a number, a float, or a cast into a `VARCHAR(n)` that truncates
  (PostgreSQL) keeps none. Implicit casts in a comparison follow the same
  table. Only DuckDB's entries are probed so far.
- **Star modifiers.** `* EXCLUDE`/`REPLACE`/`RENAME` (DuckDB, Snowflake),
  `* EXCEPT`/`REPLACE` (BigQuery, ClickHouse) and `* EXCEPT` (Databricks,
  Spark) expand into the columns they select. Snowflake's `ILIKE`,
  ClickHouse's `APPLY` and `COLUMNS(...)` stay opaque and warn
  `unsupported-construct`.


Each dialect fact is argued, with its sources and probe results, in [docs/dialects.md](https://github.com/polvoazul/sqlassert/blob/main/docs/dialects.md).
