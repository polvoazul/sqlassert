# Dialects

`sqlassert/dialects.py` holds one `DialectSemantics` per SQLGlot dialect name:
what that dialect means by the constructs the rules depend on. `ir/convert/`
reads it while lowering; the rules never see a dialect, only the IR it
produced (Builtin flags, column comparison types, Knowledge and Property
Declarations). This page argues each entry and says how soundness is judged
for dialects the oracle does not run.

## Support levels

Not every dialect is fully supported. Each fact a dialect states (a flag, a
Builtin fact, a result type, a table function) has a provenance in
`docs/dialect-provenance.json`: probed on the engine, read in its docs, or
**tentative**, written from memory and not yet checked. A tentative fact can
be wrong, and a proof that rests on a wrong fact is wrong, so in a dialect
with tentative facts a PROVED assertion can be a mistake. The rule:

- **High support:** no tentative fact.
- **Low support:** at least one tentative fact.

| Dialect | Support |
|---|---|
| DuckDB | high |
| SQLite | high |
| PostgreSQL | low |
| MySQL | low |
| ClickHouse | low |
| Trino | low |
| Spark | low |
| Databricks | low |
| Snowflake | low |
| BigQuery | low |
| Redshift | low |
| Hive | low |
| Oracle | low |

The table is as of this commit. Probing a dialect's tentative facts
(`scripts/certify_dialects.py`, "Certifying facts" below), or citing the
engine's docs for them, moves the dialect to high support. Count the
tentative facts per dialect with

```sh
jq -r 'to_entries[] | "\(.key) \([.value[] | select(has("tentative"))] | length)"' docs/dialect-provenance.json
```

The level covers recorded facts only. A few claims below that hold "in every
dialect" (how a CASE or a recursive CTE is typed, "Types of computed
expressions") are probed on DuckDB alone and from memory elsewhere, SQLite
included.

## The rule for every flag

A flag claims what the dialect's latest release does under its default
settings, with strict modes on ([ADR 0006](adr/0006-model-only-current-strict-engines.md)).
Where a setting decides a fact, the default decides it: Spark and Databricks
under ANSI mode, MySQL (8.4 and later) under its default strict `sql_mode`,
so `||` is OR. Older versions and settings that loosen what the engine checks
or accepts are out of scope: a looser `sql_mode`, `PIPES_AS_CONCAT`,
`ONLY_FULL_GROUP_BY` off, `INSERT IGNORE`, Spark with ANSI mode off, Spark 2,
MySQL's `foreign_key_checks = 0`. So is a setting that changes the default
collation (DuckDB's `default_collation`, Snowflake's `DEFAULT_DDL_COLLATION`,
Oracle's `NLS_COMP`): text compares under the engine's shipped default.
sqlassert supports no other collation: a `COLLATE`, in an expression or a
column definition, is opaque and warns `unsupported-construct`, and a column
declared with one is untyped, so nothing about its values is proved through
equality or domains (its nullability and keys still hold). On a legacy version or a permissive setting a result may not
be sound. SQL that standard SQL rejects is not given a meaning because a
flavor accepts it (SQLite's column neither grouped nor inside an aggregate):
it is opaque and warns `unsupported-construct`. Where the default behaviour
is not established (not certified on the engine, nor stated in its docs), the
fact is written from memory and recorded tentative, which makes the dialect
low support ("Support levels"). A dialect not listed gets `DialectSemantics()`:
cautious arithmetic and collation (the behaviour before dialects were
listed; see "Not done"), no function result types, and no property for a
function whose properties differ by dialect (`||`, `concat`).

## Semantics by dialect

| | DuckDB | Postgres | MySQL | Snowflake | BigQuery | Databricks / Spark | Redshift | Trino |
|---|---|---|---|---|---|---|---|---|
| `+ - *` and numeric functions never NULL (`checked_arithmetic`) | yes | yes | yes (overflow raises; text reads as a number) | yes (tentative) | yes | yes (ANSI mode) | yes | yes |
| CAST, and a date function's implicit cast, never NULL (`checked_cast`) | yes | yes | no (`CAST('x' AS DATE)`, `year('x')` are NULL) | yes (tentative) | yes | yes (ANSI mode) | yes | yes |
| `/ // %` never NULL (`checked_division`) | no (`n % 0` is NULL) | yes | no | yes | yes | Databricks yes; Spark no (its docs: `div` by zero is NULL) | yes | yes |
| `sum`, `avg` of non-null values never NULL (`checked_sum`) | yes | yes | yes (an integer sum is an exact DECIMAL; no infinity or NaN) | no (not documented) | yes | Spark yes; Databricks no (NaN not documented) | no (not documented) | yes |
| comparisons never NULL (`casts_raise`) | yes | yes | yes (strict `sql_mode`) | yes | yes | Databricks yes; Spark no (not documented) | yes | yes (no implicit casts) |
| text without `COLLATE` compared by identity (`text_is_binary`) | yes | yes | no (`_ci`) | yes (UTF-8 by default) | yes (binary by default) | yes (`UTF8_BINARY` by default) | no (trailing spaces ignored) | yes (no collations) |
| zoned timestamp compared by identity (`zoned_timestamp_is_instant`) | yes | yes | yes (`TIMESTAMP`) | no (`TIMESTAMP_TZ` keeps the zone) | yes (`TIMESTAMP`) | yes (`TIMESTAMP`) | yes | no (keeps the zone) |
| casts that keep values apart (`casts`; ADR 0011): an integer, decimal or boolean as text, a boolean as an integer, a DATE as its midnight in a TIMESTAMP, and | a date, time, timestamp or UUID as text; a DATE as TIMESTAMPTZ; VARCHAR(n) ignores its length (probed) | a date, time, timestamp or uuid as text; a date as timestamptz (not varchar(n): it truncates) | a date, time or timestamp as text (a CHAR, compared ignoring case, so no key); not a DATE as TIMESTAMP (compared as local time) | a date as text (not a time or timestamp: the output formats drop digits); VARCHAR(n) raises for a longer value | a date, time or timestamp as text; STRING(n) raises for a longer value (not a DATE as TIMESTAMP) | a date, time or timestamp as text; a DATE as TIMESTAMP (an instant) | a date, time or timestamp as text; a DATE as TIMESTAMPTZ | a date, time, timestamp or UUID as text (not varchar(n): it truncates) |
| `\|\|` | strict | lenient (`ARRAY[1] \|\| NULL` is `{1}`) | OR | strict | strict | strict | strict | strict (arrays too) |
| `concat()` | skips NULL | skips NULL | strict (NULL past `max_allowed_packet`) | strict | strict | strict | not modelled | strict |
| `concat_ws()` | skips NULL | skips NULL | skips NULL | strict | none | skips NULL | none | not modelled (array overload) |
| `greatest()`, `least()` | skip NULL | skip NULL | strict | not modelled | not modelled | Spark skip NULL; Databricks not modelled | not modelled | strict |
| `xs[i]` NULL for a NULL `xs` | yes | yes | no (no subscripts) | no | no | Spark yes; Databricks no | no | yes |
| `EXCEPT ALL`, `INTERSECT ALL` (`set_operations_all`) | yes | yes | yes (8.0.31) | no | no | yes | no | yes |
| VALUES column of literals (`values_types`) | string, integer, bigint, decimal | string, integer, bigint (no decimal: an unscaled NUMERIC) | string, bigint for every integer, decimal (`ROW(...)` rows not lowered) | none (not certified) | none (no VALUES) | Spark string, int, bigint, decimal (engine); Databricks the same from memory | none (no column list) | string, integer, bigint, decimal |

The rows from `||` to `xs[i]` are entries of the function table
(`sqlassert/functions/table.py`, "Function table" below): one entry per SQLGlot
node, whose property function reads the flags above, or, where the properties
differ by dialect beyond them (those rows), pairs each dialect's keyword with
its own.

A VALUES column whose non-NULL values are literals of one kind is typed as
the engine types it (`DialectSemantics.values_types`, probed as
`values_type(KIND)=TYPE`), and then equality binds it as it binds a declared
column: text by identity only where `text_is_binary` holds, an integer to any
other signed integer, a decimal to a decimal of the same `DECIMAL(p, s)`. An
integer is INTEGER within its range (BIGINT in MySQL) and BIGINT up to BIGINT's
range; a decimal is typed only when written `d.f` with a whole part not
starting with 0 (`0.5` is DECIMAL(2, 1) in DuckDB and MySQL, DECIMAL(1, 1) in
Trino and Spark) and at most 18 digits either side of the point. Mixed kinds
(the engine casts or raises), NULL alone, a boolean, an exponent (DOUBLE), an
integer beyond BIGINT (HUGEINT, DECIMAL, NUMERIC or BIGINT UNSIGNED by engine)
and any expression stay untyped.

Also: SQLite primary keys may be NULL (only an `INTEGER PRIMARY KEY` may
not, and SQLGlot reads `INT` and `INTEGER` alike, so none is taken to be
non-null). ClickHouse's `concat_ws` is NULL for a NULL value, as
Snowflake's. ClickHouse arithmetic and division are checked (`1 / 0` is
`inf`, `1 % 0` raises), but not its CAST (`CAST('x' AS Nullable(Int64))` is
NULL). Oracle arithmetic, division and CAST are checked (tentative). Hive has
no checked arithmetic, and its `concat_ws` is not modelled.
`lower`, `upper` and `length` are strict and never NULL for a non-null
argument in every dialect; so is `trim`, except where `''` is NULL (Oracle:
`trim(' ')` is NULL). `abs`, `floor` and `ceil` are strict, and never NULL
for a non-null argument only where `checked_arithmetic` holds: they read text
as a number, which SQLite turns into NULL (`floor('x')`) although its
comparisons raise. `round` and `sign` are the same.
`/`, `//` and `%` by a non-zero literal are never NULL
for a non-null dividend where `checked_arithmetic` holds, even without
`checked_division` (DuckDB's `n % 2`). `nullif(a, b)` is strict in `a` only.
`left`, `right`, `substring`, `replace`, `reverse`, `translate`, `initcap`,
`lpad`/`rpad` and `strpos` are strict; a text cut (`left`, `substring`) is
never NULL for non-null arguments where `''` is not NULL and comparisons
raise (Hive and Spark read `substring(s, 'x')` as NULL), and text made longer
(`lpad`, `replace`, MySQL's `concat` and `concat_ws`) only where no result
is NULL for its length (`text_overflow_is_null`: MySQL past
`max_allowed_packet`). Where `''` is NULL, `replace(s, a, NULL)` removes `a`,
so it is strict in `s` alone. Date parts (`year`, `month`, `day`, `hour`,
`dayname`, ...) are strict, and never NULL for a non-null argument where
`checked_cast` holds and comparisons raise. A call with more
arguments (`trim(x, chars)`, `floor(x, 2)`, `week(d, mode)`) is not modelled.
`repeat` (Trino's is an array function), `split_part`, `extract` and
`date_add` are not modelled yet.
`set_operations_all` only gates suggesting `EXCEPT ALL` and `INTERSECT ALL`
(`suggest`): a wrong value suggests SQL the engine rejects, never a wrong
proof, so it is no fact and is not certified. It is off for SQLite, Oracle
(before 21c), ClickHouse and Hive, and any dialect not listed.
A CAST from JSON (or a VARIANT) may be NULL in every dialect: JSON `null` is
a value, and `CAST(JSON 'null' AS BIGINT)` is NULL (DuckDB, Trino, Snowflake's
`PARSE_JSON('null')::INT`). So a CAST is never taken to be non-null when its
operand is known to be JSON: a column declared `JSON`, `JSONB`, `VARIANT` or
`OBJECT`, a CAST to one, a JSON function, or a `COALESCE` or `CASE` of one. A
column of unknown type may be JSON, so the CAST remains potentially nullable.
A comparison (`<>`, `<`, `BETWEEN`, ...) of composites, ARRAYs, ROWs or MAPs,
is taken to be non-null only when no element of either operand is NULL
either, in every dialect: Trino's `ARRAY[1, NULL] <> ARRAY[1, NULL]` and
PostgreSQL's `ROW(1, NULL) = ROW(1, NULL)` are NULL (DuckDB's lists and
PostgreSQL's arrays compare NULL elements as equal, but are not singled out).
An operand is composite when declared or cast so, or built by `ARRAY[...]`,
`ROW(...)` or `MAP(...)` (whose elements are not modelled). Unknown column
types may be composite.
`NOT NULL ELEMENTS` declares its elements non-null, and a comparison of a
composite column or CAST without one warns (`composite-comparison`).
`greatest()` and `least()` skip NULLs in DuckDB, PostgreSQL and Spark: NULL only
when every argument is, so non-null when any argument is (`skips_null`). In
MySQL and Trino they are strict: NULL when any argument is (`greatest =
"strict"`); they may be NULL for non-null arguments there too, which is not
modelled. Elsewhere they are not modelled: Snowflake's and BigQuery's are
documented NULL for any NULL argument, and neither is certified on an engine
yet; Databricks is Spark, but only Apache Spark is certified. A subscript
(`xs[i]`, a list, array, map or struct element) is strict in its container
in DuckDB, PostgreSQL, Trino and Spark,
and may be NULL for a non-null one (an index out of range, a NULL element;
Trino raises out of range); MySQL has no subscript, and it is not modelled
elsewhere (ClickHouse returns a default value out of range, and its arrays
are never NULL). Both facts are certified on each engine they are claimed for.

`sum()` and `avg()` of non-null values are non-null (`Accumulation`) only
where `checked_sum` holds: an overflow raises or widens the type rather than
returning NULL, and NaN or an infinity is a value. DuckDB, PostgreSQL, MySQL
Trino and Spark are certified; BigQuery's docs say so. SQLite's sum of `9e999` and
`-9e999` is NULL (its NaN is NULL), so it is off there; Snowflake's and
Redshift's docs do not say, and Databricks's do not mention NaN.
MySQL's DOUBLE sum that overflows returns 0, not an error: wrong, but not NULL.
`concat_ws()` is modelled only where it is listed: a NULL separator makes it
NULL everywhere, but whether a NULL value is skipped differs.

Trino has no key constraints: its `CREATE TABLE` rejects `PRIMARY KEY`,
`UNIQUE` and `REFERENCES`, so a key in SQL read as Trino's describes a table
held elsewhere, and is Knowledge like any declared key; `NOT NULL` is
enforced where a connector accepts it. Its VARCHAR compares by code point and it has no collations; its
connectors keep that by not pushing text predicates down where the source
compares differently (MySQL: none; SQL Server: only on case-sensitive CHAR,
otherwise re-checked in Trino; PostgreSQL: `=` and `<>`, not ranges, unless
the experimental `enable_string_pushdown_with_collate` is on, which is out
of scope like DuckDB's `default_collation`). `CHAR` pads, as everywhere. Trino
spells no integer division (`//`, `DIV`), `ILIKE` or shift operator, and
SQLGlot reads `bitwise_left_shift()` as an opaque function: those Builtins
never occur in Trino SQL. `DOUBLE` division by zero is `Infinity` and `%`
is `NaN`, both non-null; `NaN = NaN` is false (DuckDB and PostgreSQL: true).

PostgreSQL `NUMERIC` with no scale (`unscaled_decimal`) keeps each value's own
scale: `1.0 = 1.00`, but their text differs, so such a column is neither
compared by identity nor exact; `NUMERIC(10, 2)` is both. DuckDB, MySQL,
Snowflake, BigQuery and Redshift give a bare `DECIMAL` a fixed scale.

A TIMESTAMP WITH TIME ZONE (`zoned_timestamp_is_instant`; SQLGlot reads
MySQL's, BigQuery's and Spark's `TIMESTAMP` as one) holds an instant in
DuckDB, PostgreSQL, MySQL, BigQuery, Spark and Redshift: the zone it was
given only converts it, so equal values are identical and their text, in the
session's zone, is equal too. Trino, Snowflake's `TIMESTAMP_TZ` and Oracle
keep the zone: `TIMESTAMP '2024-01-01 01:00 +01:00'` equals
`TIMESTAMP '2024-01-01 00:00 UTC'`, yet the two cast to different `VARCHAR`,
`DATE` or local `TIMESTAMP` values. There a zoned timestamp is not compared by
identity, and a comparison with a `CAST` of a zoned column warns
(`zoned-timestamp-cast`): its result depends on the zone each row was given.
A dialect not listed is taken to keep the zone.

MySQL ENUMs (`enum_strips_trailing_spaces`): strict mode rejects a value
outside the members (the `''` MySQL stores for one outside strict mode or
under `INSERT IGNORE` is out of scope), and MySQL strips trailing spaces from
members, so an ENUM column's domain is its members without trailing spaces.
Its comparisons follow the column's
collation, so `e = 'A'` keeps the member `'a'`; ENUM narrowing never treats
distinct strings as distinct values there.

MySQL `||` is OR, as SQLGlot parses it: the default `sql_mode` has no
`PIPES_AS_CONCAT` (ADR 0006), so `a = 1 AND b || c` is `(a = 1 AND b) OR c`.
MySQL 8.4 deprecates `||` as OR; a deprecation is no reason to warn.

## Declared constraints (decision)

Every declared constraint is Knowledge, in every dialect, whether or not the
engine checks it ([ADR 0012](adr/0012-trust-every-declared-constraint.md)):
PRIMARY KEY, UNIQUE, FOREIGN KEY, CHECK, NOT NULL and unique indexes, in the
SQL or the catalog. Snowflake, BigQuery, Redshift and Databricks keys,
SQLite foreign keys, a MyISAM table's foreign keys, keys in Trino or
ClickHouse SQL, and constraints marked `NOT ENFORCED`, `NOT VALID` or
`DEFERRABLE` all prove what they state, with no warning. If the data
violates one, proofs that rest on it are wrong; the risk is the declarer's.
Issue 83 is the opt-out, not planned.

What a constraint means is still per dialect: a SQLite PRIMARY KEY does not
make its columns non-null (`primary_key_not_null`), and a CHECK proves only
in the shapes sqlassert reads (`col IN (...)`, `col = v`, joined by AND).

## Catalog fetchers

`discovery/information_schema.py` is one fetcher over any DB-API connection
(no driver is a dependency) that reads the standard `INFORMATION_SCHEMA`
views: `TABLES`, `COLUMNS`, `TABLE_CONSTRAINTS`, `KEY_COLUMN_USAGE`,
`REFERENTIAL_CONSTRAINTS`, `VIEWS`. A subclass per dialect overrides only
the hooks whose standard view is missing or incomplete there:

- DuckDB: `duckdb_*()` catalog functions. Unique indexes come from
  `duckdb_indexes()`, which lists only those `CREATE INDEX` made (not the
  ones backing a key); one with an expression key part is skipped (its
  stored `CREATE INDEX` is parsed to tell). DuckDB has no partial indexes.
  CHECKs come from `duckdb_constraints()`'s `expression`; DuckDB checks
  every one, and cannot add one by `ALTER TABLE`.
- Postgres: every hook reads `pg_catalog`, since `information_schema` shows a
  constraint only to a role with a privilege on its table other than SELECT,
  and a view's text only to its owner. It reads every declared constraint
  (CHECKs included, column- and table-level alike, from `pg_get_expr`),
  unique indexes over plain key columns (not `INCLUDE` ones, no `WHERE`, no
  expression), and no foreign key onto a table with row-level security (it
  may hide the referenced row). A table others inherit from returns their
  rows, which its keys, NOT NULLs and CHECKs need not cover, so it is
  columns only. A column under a nondeterministic
  collation is reported untyped, since the default compares by identity and
  it does not.
  Names that differ only in case are distinct relations, and the analysis
  does not keep a name's quoting, so a name denotes a relation spelled as
  written or folded to lower case, and none when relations spelled both ways
  are on its search path (`t` and `"T"`: whether it was quoted decides).
- MySQL: `COLUMN_TYPE` (an ENUM's members), unique indexes from `STATISTICS`
  with no functional key part, foreign keys from `KEY_COLUMN_USAGE`'s
  `REFERENCED_*` columns, CHECKs from `CHECK_CONSTRAINTS`, NOT ENFORCED
  ones too (its `CHECK_CLAUSE` escapes each quote and backslash once more, which is
  undone).
- Redshift: `current_schema()` only, and view text from `pg_get_viewdef`.
  Redshift has no indexes.
- Snowflake: key columns from `SHOW PRIMARY / UNIQUE / IMPORTED KEYS`, as
  Snowflake has no `KEY_COLUMN_USAGE`; `VIEW_DEFINITION` is a whole
  `CREATE VIEW`. It has no unique indexes (a hybrid table's indexes are not
  unique).
- BigQuery: each dataset's own `project.dataset.INFORMATION_SCHEMA`; the
  fetcher is given the project and default dataset. Foreign keys come from
  `CONSTRAINT_COLUMN_USAGE`, which does not order columns, so only
  single-column ones are read.
- Databricks: the standard views, with `?` parameters. A Delta table's
  CHECKs come from its `SHOW TBLPROPERTIES` (`delta.constraints.<name>`),
  since Unity Catalog's `CHECK_CONSTRAINTS` is reserved and empty. One table whose properties cannot be read keeps its other
  facts. Unprobed.
- Trino: each catalog's own `catalog.information_schema`, with `?`
  parameters; a name may be qualified by any catalog. It has no constraint
  views, and does not surface keys a connector's source enforces, so it
  reports NOT NULLs and no keys.

Snowflake, BigQuery, Redshift and Trino have no CHECK constraints, so their
fetchers read none.

A CHECK is read as the text of its condition, and the hydration declares it
with its table, so the parser reads it as the same CHECK written in SQL
(ADR 0005): the same Enumerated Domains and the same
`ignored-check-constraint` warning for a shape it does not read, whose
origin is the catalog table (kind `catalog`). The CHECK
reading accepts the forms an engine stores a CHECK in: PostgreSQL's
`col = ANY (ARRAY[...])` for `col IN (...)`, a literal cast to a type that
keeps its value (`'x'::text`, `(2)::numeric`, `'-1'::integer`), a VARCHAR
compared as TEXT (`(col)::text`), and MySQL's charset introducers
(`_utf8mb4'x'`).

BigQuery, Databricks and Trino have no unique indexes either. A unique
index is a Unique Set exactly as `CREATE UNIQUE INDEX` in the SQL is, a lax
key like UNIQUE (NULLs repeat); one over the same columns as another key is read once.

Collation is the dialect's default, the only one sqlassert supports:
per-table and per-column collations are not read, except that a column
declared with a `COLLATE` in DuckDB, or under a nondeterministic collation in
Postgres, is reported untyped, so it is never taken to compare by identity.

Every declared constraint is reported, whatever the catalog says of its
enforcement (`RELY`, `NOT ENFORCED`, `NOT VALID`, `DEFERRABLE` are not
read), and `DatabaseKnowledgeFetcher.bind` makes it Knowledge, as
`ir/convert/` does for constraints written in SQL (ADR 0012).

## Judging soundness without DuckDB

The soundness oracle runs DuckDB only. For the other dialects the choice is a
written mapping, plus a live PostgreSQL run of the catalog fetcher
(`tests/test_postgres_catalog.py`, with `SQLASSERT_PSQL` naming a psql
command, e.g. `docker exec -i pg psql -U postgres`).

The mapping: every rule is dialect-independent and already judged by the
DuckDB oracle. A dialect changes only the inputs the rules read, through the
flags above, so a dialect's analysis is sound when (a) the rules are, which
the oracle checks, and (b) each flag it sets is true of that dialect. (b) is
established fact by fact ("Certifying facts"): on the engine where one runs locally,
from vendor documentation otherwise (BigQuery, Redshift, Spark and Databricks
`checked_arithmetic`, and Snowflake, BigQuery, Redshift and Databricks
`checked_division`: overflow and division by zero raise, in Spark and
Databricks under ANSI mode, their default;
`TRY_`, `SAFE_` and `DIV0` variants are separate functions SQLGlot parses
apart), and not at all for a tentative fact. So (b) is established only in a
high-support dialect ("Support levels").

Where a flag is *weaker* than DuckDB's (MySQL, Spark, warehouse text,
keys), the dialect proves a subset of what DuckDB would, so the DuckDB
oracle's judgement of the same rules covers it. The `.sqltest` cases in each dialect
(`tests/dialect_*.sqltest`) pin each flag's effect.

## Types of computed expressions

An expression has the type of a column declared with it when it is known
(`rules/value_typing.py`, `scalar_typing`): a select item (projected, a
grouping key, a DISTINCT or QUALIFY item) has its expression's, and so does an
operand of any equality. The type says how values compare, never that the
expression is injective. Where a claim has no flag it holds under every
setting of every dialect, or the construct stays untyped. Provenance: DuckDB 2.0.0, probed with `typeof` (the
cases are in `tests/computed_select_item_types.sqltest`); every other engine
"from memory". None is in `docs/dialect-provenance.json`: no flag is
certified by `scripts/certify_dialects.py`.

- `CAST(x AS T)` and `TRY_CAST` (a failure is NULL, which equals nothing) are of
  type `T`, as a column declared `T` is: identity comparison, binary text and
  exact numeric follow `DialectSemantics` (`text_is_binary`, `unscaled_decimal`,
  `zoned_timestamp_is_instant`), so a cast to TIMESTAMP WITH TIME ZONE is
  identical only where it is an instant (not Trino, Snowflake, Oracle). A cast
  to text is text whatever its operand: text compares under the default
  collation, the only one supported. Standard SQL in
  every dialect; SQLite has no column types (a declared one is an affinity, a
  cast to `DATE` is `NUMERIC`), where a declared column is typed by the same
  rule, so the claim is no weaker there than for columns.
- `CASE`, `IF`, `COALESCE` (`NVL`, `IFNULL`) and `NULLIF` whose non-NULL
  results (a missing ELSE and a NULL literal are none) are all of one type
  are of that type: the standard's union type of identical types, in every
  dialect. Their results are typed the same way, so a nested CASE, or a
  literal of a type the dialect claims (below), is a typed result. Results
  that are signed integer types of different widths, or integer literals (within INT) beside them, are an
  integer type, labelled by the widest (DuckDB: `CASE WHEN c THEN smallint_col
  ELSE 0 END` is SMALLINT and `COALESCE(int_col, bigint_col)` BIGINT, both an
  integer type; engines differ in which, none in being exact). A string literal
  beside text compared by identity is text: DuckDB VARCHAR (probed); Postgres
  resolves the literal as the column's type and Trino as `varchar(n)`, from
  memory, as are Snowflake, BigQuery, Spark and Databricks (their text type). Results of
  different types stay untyped: the hazard `Mixed CASE types` is for them. A
  CAST, to text too, has the type it names.
  `NULLIF(a, b)` is read as a CASE over `a` and `b`: DuckDB returns the type of
  `a` (`NULLIF(int, 1.5)` is INTEGER), but another engine may compare in the
  common type.
- A call of a function whose result type the dialect fixes, whatever its
  arguments' types (a string keyword in the function table,
  `result_type(Node)=TYPE`), has that type; one whose type follows one
  argument's (`Keep(i)`, `OnArg(i, {FAMILY: ...}, otherwise=...)`,
  `result_type(Node,ARGTYPE)=TYPE`, or `result_type(Node,*)==` where it keeps
  any argument type) has the type the dialect gives for that argument's
  family, and stays untyped for an argument of a family not listed or of
  unknown type (a BIGNUMERIC or a MAP has no family, so
  it is untyped there). A function
  SQLGlot does not know is keyed `Anonymous:<name>`. DuckDB's are certified on the engine, probed over every
  argument type it accepts; every other dialect's are tentative
  (`docs/dialect-provenance.json`: probed by hand on Postgres 18.6, MySQL 8.4,
  ClickHouse 26.10, Trino 484 and Spark 4.3, read in the docs for the
  warehouses, Hive and Oracle, Databricks taken as Spark), until a probe
  certifies them. A function whose type depends on an argument's shape is
  not claimed (DuckDB's `regexp_extract` is a STRUCT for a list of group
  names, `concat` and `repeat` of lists are lists, as Spark's `concat`, `||`
  and `reverse`), nor where a text result carries its argument's length
  (MySQL, Trino). `date_trunc` of a DATE is a TIMESTAMP in DuckDB and Spark, a
  TIMESTAMPTZ in Postgres; it keeps the argument's type in Trino, Snowflake
  and BigQuery. SQLite claims none: a value's type is its own. ClickHouse
  wraps a result in Nullable or LowCardinality as its argument is, which the
  bare type claimed misses.
- `row_number() OVER (...)`, written exactly so (its Unique Set with the
  partition keys needs that), is an integer type that is never NULL, typed
  as `BIGINT` wherever it is written (an
  integer, not claimed to be that one: DuckDB `typeof` gives BIGINT; SQLite
  `typeof` gives `integer`; from memory, Postgres, Trino and Redshift BIGINT,
  MySQL BIGINT UNSIGNED, Spark, Databricks and Hive INT, BigQuery INT64,
  Snowflake NUMBER, ClickHouse UInt64). Its Unique Set with the partition keys
  needs no flag: the numbers are 1..n within each partition, whatever the
  engine (NULL keys form one partition, DuckDB probed). RANK, DENSE_RANK and
  NTILE repeat and claim nothing.

- A column of a recursive CTE (or view) has exactly the type of the base case's
  column, whatever the recursive arm computes, in every dialect: the recursive
  arm reads it typed (`RecursiveRelation.typed_by`), the CTE's own column, the
  set operation's, takes the base case's type alone (`SetOperation.recursive`),
  and so does every reference to the CTE. DuckDB casts the recursive arm to the
  base case's type (probed on DuckDB 2.0.0: base `1::INTEGER`, recursive arm
  `n * 1.5`, gives an INTEGER column with the values 2, 3, 5). Every other
  modelled dialect is read the same way, from memory and not probed: Postgres
  rejects an arm of another type, MySQL infers the columns' types from the base
  case alone, and for Trino, BigQuery, Snowflake, Spark, Databricks, Redshift
  and Hive it is the assumption that they do one or the other. Typing only: the
  base case's values, NULLs, keys, domains and lineage are not shared, since the
  recursive rows differ; both arms still contribute them to the CTE's own
  column. With several base arms (`a UNION b UNION recursive`) the base case is
  the set operation of them, typed where they share a type, as any non-recursive
  set operation is. A body that never reads itself (`WITH RECURSIVE` with no
  self-reference) is an ordinary set operation, typed where both arms share a
  type. A column alias list (`r(a, b)`) names the base case's columns by
  position; a base case whose columns are not all known, or whose name appears
  twice, types no reference to the CTE from its recursive arm (the CTE's own
  column is still typed by position).

## Expressions an ON equality binds

For one row of a join's other input, an expression of that row's columns is
one value, so an ON equality `m.c = f(o.x)` fixes the matched column `c` for
each `o` row, if the comparison fixes `c` (`fixes`, `rules/join_cardinality.py`,
`_bound_columns`). `f` is any deterministic expression (`ir.determinants`:
no volatile or user-defined function, aggregate, window or subquery); it
need not be injective, nor `x` compared by identity, since it is one row.
`-m.c = o.y`, `m.c + 1 = o.y` or `m.c * 2 = o.y` fixes `c` too, only because
the matched side is one-to-one in one column (`reflected_column`: each
Builtin's property function says which argument it reflects equality in,
[ADR 0011](adr/0011-builtin-properties-are-functions-of-their-arguments.md);
`+`, `-` and negation over exact numbers, `*` by a non-zero literal, in every dialect: values
are assumed to stay in range, [ADR 0007](adr/0007-exact-comparisons-assume-values-in-range.md),
so an engine that wraps or turns to a float on overflow is read as one that
does not).
So is a CAST where the dialect's cast table keeps different values different
(`DialectSemantics.casts`, below): `CAST(m.n AS VARCHAR) = o.code` binds `n`.
`CAST(m.ts AS DATE) = o.day` binds nothing of `m`, two times of one day being
one date, while `m.day = CAST(o.ts AS DATE)` binds `day`.

An equality asks one of two questions ([ADR 0009](adr/0009-equal-and-fixing-comparisons.md),
`rules/value_typing.py`). `fixes(bound, value)`: once `value` is known, at most
one value of `bound` makes it TRUE; join keys, dependencies and pinning ask
it. It holds when the comparison is equal, or when the engine casts one side
into the other's type keeping different values different, both compared by
identity (the cast table, below: a DATE beside a TIMESTAMP is its midnight,
so each fixes the other though they are not the same value).
`exact_comparison`: the comparison is equal, a TRUE one meaning one value on
both sides; what an equality merges (Equality Groups), the domains and
coverage it moves, and the Hazard `Lossy comparison` ask it, the same in
every dialect (ADR 0007): both operands have a type,
and either both are text compared by identity, or both have one type whose
equal values are identical, or both are exact numbers (integers of any width,
signed or unsigned, decimals of any precision or scale, exact literals: the
engine widens both to a common type, which loses nothing in range, and each
side has a fixed scale), or one is a string literal and the other a date, time
or timestamp compared by identity (the literal is read as that type). A
decimal declared without a scale where it keeps each value's own
(`unscaled_decimal`) has no type. A float binds nothing in either direction
(`-0.0 = 0.0`, and a BIGINT compared with a DOUBLE rounds: 2^53 and 2^53 + 1
are equal there), and neither does anything of unknown type. The Hazard
`Lossy comparison` warns on a float whatever the other side, and on text
compared with a number, a string literal included (`n = '5'`), in every
dialect.

The cast table ([ADR 0011](adr/0011-builtin-properties-are-functions-of-their-arguments.md),
`ir.CastTable`) says of a cast from one type to another whether it keeps
each value (widening), changes values but keeps different ones different
(injective), or may make two values one (lossy, ADR 0009). An explicit CAST
asks it, and so does a comparison of two types, for the side the engine
casts: within a family the narrower, else the earlier of integer, decimal,
float or of date, timestamp, zoned timestamp, and text beside anything else.
Within a family the rules are the same in every dialect: an integer into one
at least as wide, a decimal into one with at least its scale and integer
digits, text into unsized text or text at least as long, a time or timestamp
into its own precision or a declared finer one; an integer into a decimal with
room for its digits, a decimal of scale 0 into an integer that holds them. Any
other type casts only to itself. Across families, each dialect lists the
pairs that keep values apart (`DialectSemantics.casts`, "Semantics by
dialect"; Hive's and ClickHouse's are the common ones, ClickHouse with a UUID
as text, Oracle's write no date or time as text, its NLS formats dropping the
time of day and two digits of the year, and SQLite has none), and
every other pair is lossy: text read as anything else (`'01'` and `'1'`), a
float (it rounds, and `-0.0 = 0.0`), a timestamp beside a zoned one (local
times repeat and skip), narrowing. A cast keeps a key only into a type
compared by identity: an integer as MySQL's CHAR does not. A cast that raises
for some value keeps keys too: it removes no row, it fails the query. Each
entry is certified as `cast(T->U)=KIND` (as many distinct values after the cast
as before, over values chosen to break it; a DATE equal to its midnight but
not a later time that day); probed on DuckDB, tentative elsewhere.

An operand has a type where `scalar_typing` finds one: a column's declared
type (or its expression's); a CAST's (`ir.Call.typing`, the claim of `Types of
computed expressions` above); a literal's (below); `count(...)`, an integer;
arithmetic, in every dialect (ADR 0007: overflow is not modelled): `+`, `-`,
`*` and negation of integers is the widest integer, the negation of an exact
number has its type, any other of these over exact numbers is a decimal whose
precision is not claimed (an exact number, so it compares by value with any
other), and any arithmetic with a float operand is a float. A quotient, a
remainder, any other call, and anything of an operand with no type, is
untyped. Probed on DuckDB 2.0.0 with `typeof`: `-x` is `x`'s type for TINYINT
through HUGEINT, DECIMAL(10,2) and DOUBLE; `x + 1`, `10 - x` and `i * 2` keep
an INTEGER and a BIGINT; `DECIMAL(10,2) + 1` is DECIMAL(13,2) and `+ 0.5`
DECIMAL(11,2); `x / 2` of integers is a DOUBLE; `1e0 + 1` is a DOUBLE. Every
other engine, from memory: integer arithmetic is an integer type or, past its
range, an error, a wrapped value (ClickHouse), a DECIMAL (MySQL's `-x` of the
least BIGINT) or a REAL (SQLite), none of which is modelled.

A literal has a type from its kind (`IrParser._literal_typing`): a string is
text (compared by identity where the dialect's is; DuckDB `typeof`: VARCHAR);
a boolean a BOOLEAN; an integer an INT where it fits, else a BIGINT (DuckDB:
INTEGER, BIGINT, then HUGEINT, which here is a decimal); a number of more than
38 digits none (DuckDB turns it into a DOUBLE). A number written with a point
(`0.1`) or an exponent (`1e0`) has the type `DialectSemantics.literal_types`
names for its kind, as the engine spells it, and none where it names none:
an exact type makes it an exact number (one value, so its own scale does not
matter), a float a float. Each is a fact of `scripts/certify_dialects.py`
(`literal_type(kind)=TYPE`), probed with the engine's type function (`typeof`,
`pg_typeof`, `toTypeName`, SQLite's storage class; for MySQL, the column of a
table made from the literal), else cited, else a best guess from memory
marked tentative until probed. Claimed: `0.1` exact and `1e0` a float in
DuckDB, MySQL, Trino, Spark, Databricks and Redshift (tentative); both exact in
PostgreSQL (`numeric`), Oracle (`NUMBER`) and Snowflake (`NUMBER`: `1e10` is
documented, `0.1` tentative); both floats in BigQuery, ClickHouse, Hive and
SQLite.

IS NOT DISTINCT FROM also matches NULL to NULL, so it fixes a column non-null
only where the other operand is never NULL: `ir.total` of it, over columns
proved non-null. `=` never matches a NULL operand, so an expression that is
NULL for a value (NULLIF, TRY_CAST, a CASE without ELSE) only removes
matches and does not change `definite`; those are untyped anyway.

## Stars and names

Two facts about the names a SELECT's output has decide whether a column can be
bound by name or position. DuckDB and SQLite are probed
(`tests/test_using_star_probe.py`, DuckDB 2.0.0 and SQLite 3.50.4), as are
MySQL 8.4.13, Postgres 18.6 and Trino 484 for a star over a USING join; every
other engine is **from memory**, not probed, and the standard is assumed (an owner decision).

**Star over a USING join.** `*` over `a JOIN b USING (c1, c2)` has each USING
column once, as the merged column (the left input's for INNER and LEFT, the
right's for RIGHT, `COALESCE(a.c, b.c)` for FULL), and then the inputs' other
columns; `a.*` keeps all of a's columns, `a.k` included. Where the merged
column sits is the engines' difference:

| | DuckDB, SQLite | MySQL | every other engine modelled |
|---|---|---|---|
| `*` over `a(x, k, m) JOIN b(y, m, k, z) USING (k)` | `x, k, m, y, m, z`: the column stays at its left input's position and the right input's is dropped (probed; `USING (m, k)` is `x, k, m, y, z`, the order of the inputs, not of the list; a nested `JOIN c USING (k)` merges the same `k`) | `k, x, m, y, m, z` (probed, MySQL 8.4.13) | `k, x, m, y, m, z`: the USING columns first, in USING-list order, then the left input's others, then the right's (SQL standard; probed on Postgres 18.6 and Trino 484, from memory for the rest) |
| `USING (m, k)` | `x, k, m, y, z` | `k, m, x, y, z`: the USING columns first, in the left input's order, not the list's (probed) | `m, k, x, y, z` (probed on Postgres and Trino) |
| `DialectSemantics.using_star_order` | `"left_position"` | `"left_order"` | `"standard"` |

A USING name that is not one column of each input (or is a name an engine may
have renamed, below) leaves the join's columns unknown: a star over it stays
unexpanded.

**Duplicate output names of a derived table.** A subquery, CTE, view or
aliased join whose outputs repeat a name:

| | |
|---|---|
| DuckDB | renames the later ones `k_1`, `k_2`, ... (case-insensitively: `k`, `K` gives `K_1`), and a real `k_1` in the way becomes `k_1_1` (probed: `SELECT 1 AS k, 2 AS k, 3 AS k_1` is `k, k_1, k_1_1`; `k, k_1, k` is `k, k_1, k_2`; a view and a CTE the same) |
| SQLite | renames the later ones `k:1` (probed) |
| Postgres, MySQL, Redshift, Snowflake, BigQuery, Databricks / Spark, Trino | from memory: reject a reference to the repeated name as ambiguous (MySQL rejects the derived table itself); none is known to rename |

So which column `s.k_1` is depends on the engine, and the real `k_1` is not
`s.k_1` in DuckDB. sqlassert treats every dialect like DuckDB, best effort
([ADR 0008](adr/0008-best-effort-on-sql-the-user-should-fix.md)): the first
column of a name keeps it and a reference to it warns
`ambiguous-duplicate-column`, no name reaches a repeat, and any reference to
`<repeated>_<digits>` (or `<repeated>:<digits>`) in that derived table binds
nothing and warns the same. The warning is a new code,
not `ambiguous-column`, whose message is about columns a connection would
supply; this one is about the SQL, which a connection cannot answer, so
`analyze_database` keeps it. A reference that is an error in an engine
needs no meaning there.

**Star modifiers.** `DialectSemantics.star_modifiers` lists the modifiers a
star (`*`, `t.*`) takes, each with DuckDB's meaning: EXCEPT drops the named
columns, REPLACE puts its expression in its column's place under its name,
RENAME renames a column in place; the other columns keep their order.

| | EXCEPT (EXCLUDE) | REPLACE | RENAME | opaque |
|---|---|---|---|---|
| DuckDB | `* EXCLUDE (c)` | yes | yes | `COLUMNS(...)` |
| Snowflake | `* EXCLUDE (c)` | yes | yes | `ILIKE` |
| BigQuery | `* EXCEPT (c)` | yes | no | |
| Spark, Databricks | `* EXCEPT (c)` | no | no | |
| ClickHouse | `* EXCEPT (c)` | yes | no | `APPLY(f)`, `COLUMNS('re')`, `EXCEPT STRICT` |
| PostgreSQL, MySQL, SQLite, Trino, Redshift, Hive, Oracle | no | no | no | |

Probed (`star_modifier(KIND)`, a UNION with the row expected and the columns
read by name, for `*` and `s.*`) on DuckDB 2.0.1 and ClickHouse 26.10.3.7,
and by hand on Spark 4.3.0; from memory for Snowflake, BigQuery and
Databricks. A modifier the dialect does not have, `ILIKE`, `APPLY`, and any
`COLUMNS(...)` (which and how many columns the data's names decide) make the
select opaque and warn `unsupported-construct`, as does a star whose
modifiers name a column twice or a name that is not exactly one column of the
star's input. So engine differences never matter: the order Snowflake applies
them in (EXCLUDE, REPLACE, RENAME), whether an unknown name is an error (most
engines) or ignored (ClickHouse without STRICT), and Spark's `EXCEPT (s.f)`,
which drops the field f of a struct column s (a name qualified by a column of
the star stays opaque). ClickHouse names are case-sensitive and EXCEPT
ignores `B` where the column is `b`, so there a modifier must spell its
column exactly (`case_sensitive_names`); elsewhere names match regardless of
case (probed with `B` on DuckDB and Spark).

## Table functions

A table function or UNNEST in FROM has the columns the dialect fixes for it
(`DialectSemantics.table_functions`, probed as `table_function(NAME)=COLUMNS`),
and its rows nothing is known of: an opaque relation, no key, no dependency,
no type. `SELECT *` over the call returns exactly those columns whatever its
arguments; an alias column list renames the leading ones, and an alias with no
list names the one column of a function in
`DialectSemantics.alias_named_table_functions` (DuckDB: `range(3) AS r` has
column `r`, though `r.range` also resolves, which is not modelled; not Spark's
`range(3) AS r`, whose column stays `id`). A function not listed, an UNNEST of
several arguments or `WITH ORDINALITY` (also on a function call), a
schema-qualified function (it may be the user's own), a call whose alias column
list is longer than its claimed columns (it returns more: an UNNEST of a map or
of an array of rows) and any function of another dialect keep columns unknown:
an incomplete schema, so an unqualified name beside it is an `ambiguous-column`
warning, and the call is an `unsupported-construct`.

| | DuckDB 2.0.0 | SQLite 3.50.4 | BigQuery | Redshift | Spark, Databricks |
| --- | --- | --- | --- | --- | --- |
| `json_each`, `json_tree` | `key`, `value`, `type`, `atom`, `id`, `parent`, `fullkey`, `path` (probed, also with a path argument) | the same (probed with `pragma_table_info`; no alias column list exists) | | | |
| `range`, `generate_series` | one column, named like the function (`range`, `generate_series`) | none | | | `range`: the one column `id` whatever the alias (from memory) |
| `unnest` of one argument | one column `unnest`; DuckDB's FROM-clause UNNEST takes a list only | none | `UNNEST(xs) AS x`: the one column `x` (from memory) | `FROM t, t.xs AS x`, a SUPER array: the one column `x` (from memory) | |

| | Postgres | Trino |
| --- | --- | --- |
| `generate_series`, `unnest` of one array, `regexp_split_to_table` | one column named by the function, or by an alias with no column list (a function that returns a base type: `chooseScalarFunctionAlias`), renamed by a column list (probed) | |
| `jsonb_array_elements`, `json_array_elements` and their `_text` forms | the one column `value`, whatever the alias (a single named OUT parameter wins over the alias), renamed by a column list (probed) | |
| `jsonb_each`, `json_each` and their `_text` forms | the columns `key`, `value`: a record of the OUT parameters, so an alias with no column list names no column (probed) | |
| `UNNEST(xs) AS u(x)` of one array | (above) | the one column `x`; the column list must name every column, and without it the column is anonymous, so an alias alone names none (probed) |

SQLGlot reads BigQuery's `UNNEST(xs) AS x` and Redshift's `t.xs AS x` as an
UNNEST whose alias is a column list, so the column is named by it; unaliased,
the engine's column has no name, and the one named `unnest` here is never
read. Both engines spread an array of structs (an element that is an object,
in Redshift) over the struct's fields in a `SELECT *`, where this is one
column: a field is then an unresolved name (opaque, as any name the schema
does not have), never a wrong one, and a star's width differs, so a set
operation pairs its columns only where the widths agree, and those are opaque.
Provenance of the BigQuery and Redshift claims in those columns:
from memory, `tentative` in `docs/dialect-provenance.json`. No engine is
probed for them (decision: claims beyond what is already probed are made from memory).

Postgres's and Trino's table-function facts are certified on Postgres 18.6 and
Trino 484 (`scripts/certify_dialects.py postgres` and `trino`: it reads the
columns of a table made `AS SELECT * FROM` each call, with and without an alias
and with a column list; `tests/test_dialect_certification.py`). Postgres's and Trino's `unnest` of an
array of a composite type also spreads its fields over columns, where this is
one column, as in BigQuery and Redshift above, and a Trino `UNNEST` of a map has
`key` and `value`: an alias column list of more than one name reads as that and
is not modelled; without a list, as for an unaliased one, the star's width
differs. Postgres's explicit `LATERAL unnest(...)` is a `Lateral`, which is not
lowered (LATERAL is unsupported): only the implicit form (`FROM t, unnest(t.xs)`,
`CROSS JOIN unnest(t.xs)`) is modelled.

Not claimed, each from memory, and why:

- Spark and Databricks `explode`, `posexplode`, `inline`, `stack`: `col`, or
  `key` and `value` of a map, by the argument's type, which the SQL alone does
  not give. `LATERAL VIEW explode(...)`, Spark's usual form, is a `Lateral`
  that sqlassert does not lower (LATERAL is unsupported).
- Snowflake `FLATTEN` (`SEQ`, `KEY`, `PATH`, `INDEX`, `VALUE`, `THIS`) is
  written `LATERAL FLATTEN(input => ...)`, which SQLGlot parses as a `Lateral`
  (it fills the six column names in as the alias list), or `TABLE(FLATTEN(...))`,
  a `TableFromRows`. Neither is a table function source, so LATERAL blocks it
  until LATERAL is lowered (issue 42). A bare `FLATTEN(...)` in FROM, which
  SQLGlot does parse as a call, is not claimed: it is not a form Snowflake's
  docs show, from memory.
- ClickHouse `numbers(n)` (`number`; local engine, no probe) and MySQL's
  `JSON_TABLE` (its columns are written in the call).

Whatever the columns, a call whose arguments read a column of the join's left
input is evaluated once per left row (an implicit LATERAL: DuckDB, probed;
from memory Postgres, SQLite, Trino's `CROSS JOIN UNNEST`, BigQuery's
`, UNNEST(t.arr)`, Redshift's `, t.arr AS x`; Spark and Databricks need the
`LATERAL` keyword, which is not lowered, so their `range` is never taken to read
the left input), so each of
its rows belongs to one left row: the join is One To Many (`Join.lateral`),
for INNER, LEFT and CROSS joins; DuckDB rejects a RIGHT or FULL join that
reads the left input. A call whose argument holds a subquery or a lambda is
never taken to read it, since either may name a column of its own. That rows of
the left input are repeated, none or several times (a LEFT JOIN: at least once),
is what no key survives.

## UNION BY NAME

DuckDB's `UNION [ALL] BY NAME` pairs the inputs' columns by name, not position.
`IrParser._align_by_name` lowers it to the positional UNION it means: each input
read as the output's columns in order, a column the input lacks as a NULL
literal (no type, nullable). Probed on DuckDB 2.0.0: the output is the left
input's columns in its order, then the right's that the left lacks in its
order; names match without regard to case (`SELECT 1 AS X UNION ALL BY NAME
SELECT 3 AS x` is `X`, the left's spelling); a column one input lacks is NULL
there; matched columns of different types widen (`INTEGER` and `VARCHAR` give
`VARCHAR`), which the pairing's comparison-type check already refuses to type.
DuckDB rejects, probed, `INTERSECT BY NAME`, `EXCEPT BY NAME`, `CORRESPONDING`,
`BY NAME ON (...)`, a `FULL` or `INNER` mode, and a column name written twice
in an input; all of these lower opaque and report `unsupported-construct`.

| | UNION BY NAME |
| --- | --- |
| DuckDB 2.0.0 | modelled, as above (probed) |
| Snowflake | documented: matched by identifier (unquoted names without regard to case, quoted ones exactly), output in order of first appearance left to right, a column in one input only filled with NULL (docs.snowflake.com, query operators). Not modelled: its quoted-name rule differs from the case-insensitive match used here; reported `unsupported-construct` |
| BigQuery | from memory: `BY NAME` and `CORRESPONDING` with `INNER`, `FULL`, `LEFT` modes and a `BY (columns)` list. Not modelled, reported |
| Databricks | the set operator reference lists no `BY NAME` (read on docs.databricks.com); not modelled, reported |
| Postgres, MySQL, Redshift, Trino | from memory: no `BY NAME`; not probed. Not modelled, reported |

SQLGlot parses `BY NAME` and `CORRESPONDING` for every dialect, so the dialect
is checked in `_align_by_name`, not by the parser. A flag in `DialectSemantics`
would replace that check if another dialect is modelled.

## Function table

Decided in [ADR 0013](adr/0013-one-function-table.md); the generated table of every
function and dialect is `docs/site/functions.md` (`scripts/function_table_docs.py`).

`sqlassert/functions/table.py` holds what sqlassert knows of each SQL function
and operator: one `Function` entry per SQLGlot node (`Anonymous:<name>` for a
function SQLGlot does not know), never one per spelling, since SQLGlot already
turns each dialect's spelling into a node. An entry gives

- its property function (`STRICT`, `STRICT_CHECKED`, `SUM`, `CAST`, `CONSERVATIVE`,
  ...: strictness, totality and which arguments it is one-to-one in, as the
  dialect's `DialectSemantics` flags make them, ADR 0011), `one_to_one(...)` (`to_base64` of bytes, `timestamp` of a date), or `PER_DIALECT`
  where the properties differ by dialect beyond the flags (`||`, `concat`,
  `concat_ws`, `greatest`, `least`, `xs[i]`, the hashes), and then every
  keyword pairs its typing with its own property function;
- its `signatures`, the argument keys a call reads: a call carrying another
  argument is no call of the function (`floor(x, 2)` is not `floor(x)`) and is
  typed but not modelled, unless the key is in `ignores`;
- an `example` call, in DuckDB spelling (`spelling` names another dialect
  where DuckDB has none), which a test reads as the node in every dialect not
  `UNREACHABLE`, and as no such node in each `UNREACHABLE` one;
- `VOLATILE` in place of a property function for a function that is no
  function of its arguments (`now()`, `random()`, `current_date`): it has a type
  but lowers to an `OpaqueExpression` carrying it, never to a `Call`;
- one required keyword per dialect, its result type: a string (a fixed type,
  in the dialect's spelling), `Keep(i)` (argument i's type, parameters
  included), `Family(i)` (its base type, parameters dropped), `OnArg(i,
  {FAMILY: ...}, otherwise=...)` (by the argument's `ir.TypeFamily`),
  `OnLiteral(key, {value: ...}, otherwise=...)` (by a literal the call is
  written with: `extract(epoch FROM ts)`, MySQL's `str_to_date` format),
  `OnArity({n: ...}, otherwise=...)` (by the number of arguments: Postgres's
  `round(x)` and `round(x, k)`), `Common(i, j, ...)`, `target` (a CAST's),
  `UNREACHABLE` (no SQL of the dialect lowers to the node: SQLGlot has no
  spelling of it there, or reads it as another node), `ABSENT` (SQLGlot reads
  the dialect's SQL as the node, but the engine has no such function; probed as
  `absent(Node)`: the engine rejects the call), `UNDECIDED` (not looked at yet;
  a test pins how many remain, and the number may only fall) or
  `Unmodelled(Reason.X)` (looked at, not modelled, and why).

A missing keyword is an error for the type checker and at import, so every
dialect is decided explicitly. A function with a result type is a `Call` of a
Builtin with that typing (`CONSERVATIVE` properties where nothing more is
known); one without, `UNDECIDED` or `Unmodelled`, warns `unknown-function`
where it is written. An argument of unknown type gives an unknown result,
silently. Arithmetic's type is the shorthand `PROMOTED`, built from the same
words. The dialects not listed in `dialects.py` decide nothing: their entries
are `UNDECIDED`.

DuckDB's keywords are proposed from the engine: `scripts/propose_typing.py`
runs `typeof(f(x))` in the in-process DuckDB over one literal per
`ir.TypeFamily` for each entry's example, and prints the keyword it implies beside
the current one. Every other dialect's are decided from its documentation and
memory (tentative facts are true, AGENTS.md).

`ir.TypeFamily` has interval, bytes, json, array, struct and geography beside the
families the cast table classifies; the cast table has no entry for them, so
they cast only to their own type. A composite result (`split`, `array`,
`struct`, `json_extract_array`) is `Unmodelled(Reason.COMPOSITE)`: a
`ValueTyping` has no composite type. Provenance is per function and dialect
("Certifying facts"). A decision outside the vocabulary is not stated until the
vocabulary has the word.

## Certifying facts

Every claim a dialect's flags make, every Builtin fact
(`strict(op)`, `total(op)`, `skips_null(op)`) the function table
(`sqlassert/functions/table.py`) derives from them, and every function result
type (`result_type(Node)=TYPE` and `result_type(Node,ARGTYPE)=TYPE`, from the
table's keywords, `values_type(KIND)=TYPE`, from `values_types`, `literal_type(KIND)=TYPE`, from `literal_types`, `table_function(NAME)=COLUMNS`, from `table_functions`, `cast(T->U)=KIND`, from `casts`, and `star_modifier(KIND)`, from `star_modifiers`) has a provenance in `docs/dialect-provenance.json`:
`{"engine": [versions]}` when probed on a real engine, `{"doc": url, "read":
version or date}` when read in the engine's documentation, and
`{"tentative": why}` when stated from memory,
neither probed nor read: a claim to verify, recorded rather than left out.
Function facts (`strict`, `total`, `skips_null`, `reflects`, `respects`, `result_type`) share one
record per function and dialect, `function(Node)`, as weak as its weakest fact
(an `engine` record only when every fact of the function passed there), with the
type families probed (`families`) and those the engine rejected at bind time
(`rejected`); the status is bookkeeping for the "experimental" warning, not a
reason to claim less. A probe that passes replaces a `doc` or `tentative` provenance. A weak setting (unchecked arithmetic, text not
compared by identity) claims nothing and has none.
`tests/test_dialect_certification.py` checks that every fact has one, that
every fact of a local engine (DuckDB, SQLite, PostgreSQL, MySQL, ClickHouse, Trino)
that is not tentative is certified on an engine (Spark's on an engine or
documented), and reruns the DuckDB and SQLite probes.

### Every engine at once

Anything added to `sqlassert/dialects.py` (a flag, a table function) or to
the function table `sqlassert/functions/table.py` (a function's properties or
result type, "Function table") is added for every modelled dialect where the
construct exists, in the same change, not only for the engine at hand. What
is not probed or read in the docs yet goes in from memory, `{"tentative":
why}`: leaving an engine out is not an option, a wrong guess can make that
dialect's proofs wrong (it is low support, "Support levels"), and a probe
promotes the fact later. A dialect is left out only where the function or construct
does not exist in it: `UNREACHABLE` in the function table, a comment saying
so in `sqlassert/dialects.py`.

`scripts/certify_dialects.py` (not part of the package) generates one probe
per fact from the fact itself. A type grid of one fixture per `ir.TypeFamily`
(DuckDB spelling, transpiled per dialect) drives the function probes: for each
Builtin and family, wherever its property function claims `reflects` the probe
is `count(DISTINCT x) = count(DISTINCT f(x))` over the family's values, wherever it
claims `respects` for a type not compared by identity it is `f(x) = f(y)` over
values that compare equal (`-0.0`, `0.0`), and each result type is `typeof(f(x))`
over the family's ordinary value: the Builtin called with a typed NULL (strict),
with overflowing, zero-dividing and badly cast arguments (total),
with every argument NULL but one (skips_null), `sum` and `avg` of
overflowing BIGINTs and DOUBLEs, infinities and NaN (`checked_sum`; vacuous
where a DOUBLE holds no infinity or NaN),
or tables whose constraint violations it attempts (keys, text identity, ENUMs).
SQL a dialect writes differently comes from SQLGlot, and is kept only when
sqlassert parses it back to the same node; a construct the engine rejects is
VACUOUS for that engine (`^` in SQLite, an ENUM column in PostgreSQL). Each
fact runs under the engine's default settings (ADR 0006). It prints PASS,
FAIL (with the weaker setting to apply by hand), ERROR (the probe could not
run) or VACUOUS per fact, and STRONGER for a weak setting the engine would
also satisfy, to strengthen by hand when the engine is the latest release. Unless `--dry-run`, it files the engine version
under each passing fact's `engine` versions and each vacuous fact's
`undefined` ones, and removes it from each failing one; it never adds a fact
or strengthens one. An undefined fact claims nothing on that version, so
when a later version supports the construct its probe runs there and
decides. `--list` prints the probes without a connection; `--only` probes
and records the facts it names, leaving the others' provenance as it is. A probe that expects an error
(overflow, a failed cast, division by zero) declares the message it accepts as
a regex; any other error fails. A cast table entry (`cast(T->U)=KIND`) is
probed over values chosen to break it. Arithmetic's injectivity is no fact:
values are assumed to stay in range (ADR 0007), so `+`, `-` and negation over exact numbers,
and `*` by a non-zero literal, are injective in every dialect and nothing is
probed for it. Nor is a division by a non-zero literal being never NULL where
arithmetic is checked: it follows from `checked_arithmetic`, the only other
way a division gives NULL being a zero divisor.

Certification is one-off: rerun it when adding a dialect, changing a fact, or
supporting a new major version. The engines it was run on:

```sh
python scripts/certify_dialects.py duckdb       # in process
python scripts/certify_dialects.py sqlite       # in process
docker run -d --rm --name sqlassert-pg18 -e POSTGRES_PASSWORD=probe -p 55432:5432 postgres:18
python scripts/certify_dialects.py postgres --driver psycopg \
    --connect 'host=127.0.0.1 port=55432 user=postgres password=probe'
docker run -d --rm --name sqlassert-mysql84 -e MYSQL_ROOT_PASSWORD=probe -e MYSQL_DATABASE=probe -p 53306:3306 mysql:8.4
python scripts/certify_dialects.py mysql --driver pymysql \
    --connect '{"host": "127.0.0.1", "port": 53306, "user": "root", "password": "probe", "database": "probe"}'
docker run -d --rm --name sqlassert-clickhouse -e CLICKHOUSE_PASSWORD=probe -p 58123:8123 clickhouse/clickhouse-server
python scripts/certify_dialects.py clickhouse --driver clickhouse_connect.dbapi \
    --connect '{"host": "127.0.0.1", "port": 58123, "username": "default", "password": "probe"}'
docker run -d --rm --name sqlassert-trino -p 58080:8080 trinodb/trino
python scripts/certify_dialects.py trino --driver trino.dbapi \
    --connect '{"host": "127.0.0.1", "port": 58080, "user": "probe", "catalog": "memory", "schema": "default"}'
docker run -d --rm --name sqlassert-spark -p 50000:10000 -e SPARK_NO_DAEMONIZE=true apache/spark \
    /opt/spark/sbin/start-thriftserver.sh --master 'local[2]' --hiveconf hive.server2.authentication=NOSASL \
    --conf spark.sql.warehouse.dir=/tmp/wh --conf spark.driver.extraJavaOptions=-Dderby.system.home=/tmp/derby
python scripts/certify_dialects.py spark --driver pyhive.hive \
    --connect '{"host": "127.0.0.1", "port": 50000, "auth": "NOSASL", "username": "probe"}'
```

`tests/test_trino_catalog.py` runs the Trino fetcher against the same
server when `SQLASSERT_TRINO` holds its connect arguments
(`{"host": "127.0.0.1", "port": 58080, "user": "probe"}`).

The drivers (`psycopg[binary]`, `pymysql`, `clickhouse-connect`, `trino`,
`pyhive[hive_pure_sasl]`) are not
dependencies; install them where the script runs (MySQL is reached at its
port, so MySQL server 8.4 and 9 images work the same way; 8.0 is not supported). Wait for a
container to accept connections before probing. Spark (4.3, ANSI mode on by
default) runs through its Thrift server and PyHive; a full run certifies all
but the zoned timestamp probe, whose INSERT of text into a TIMESTAMP is
rejected under ANSI store assignment (that fact stays `doc`). Not certified on an engine: Databricks, Hive,
Oracle, MySQL's NDB engine, and the cloud warehouses, whose probes exist for
when credentials do.

## Not done

- A dialect not listed keeps total comparisons, as before
  (T-SQL, Oracle, Presto, Athena, ...). Oracle's `||` reads NULL as `''`, and `''` is
  NULL there, so it is left unmodelled.
- MySQL compares a number with a string as DOUBLE, so an integer column above
  2^53 (or a DECIMAL with more than 15 significant digits) is not pinned by a
  string; neither, in any dialect, by a DOUBLE. A string literal beside a
  number is not an `exact_comparison`, so nothing is pinned by it.
- MySQL `ANSI_QUOTES` makes `"x"` an identifier rather than a string, and
  `NO_BACKSLASH_ESCAPES` changes string literals; both are read as the default.
- SQLite's column types are affinities, not types: an `INTEGER` column may hold
  text. Its columns are still compared as declared.
