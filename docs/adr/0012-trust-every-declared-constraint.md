# Trust every declared constraint

A declared constraint is Knowledge in every dialect, whether or not the database checks it. This covers a PRIMARY KEY, UNIQUE, FOREIGN KEY, CHECK, NOT NULL or unique index, written in the SQL or read from a catalog. Some constraints the engine never checks: keys in Snowflake, BigQuery, Redshift and Databricks, foreign keys in SQLite without the pragma or in a MyISAM table, constraints in Trino or ClickHouse SQL, and anything marked `NOT ENFORCED`, `NOT VALID` or `DEFERRABLE`. Each still proves what it states, exactly as it would where the engine checks it, and none of them warns.

The alternative was to model enforcement, and sqlassert did until this decision:

- a per-dialect trust level for keys, foreign keys and CHECKs (enforced, `RELY` or unenforced);
- a `trust_unenforced_keys` option, on by default, through the API, CLI and dbt plugin;
- an `unenforced-constraint` warning;
- special cases for `RELY`, `NOT ENFORCED`, `NOT VALID`, `DEFERRABLE`, MySQL storage engines and column-level `REFERENCES`;
- certifier probes for each of these, and a matching per-adapter table in the dbt plugin.

The option was on by default, so nearly every user already got these proofs. All that machinery bought was an opt-out few would use, at a cost every later change paid. The person who declares a constraint is the one who knows whether the data satisfies it, as with a `/**DECLARE ...**/` marker.

## Consequences

- Where a database does not check a constraint, data can violate it, and a proof that rests on it is then wrong. That risk belongs to whoever declared the constraint. sqlassert does not warn about it.
- The SQL and the catalog agree ([ADR 0005](0005-analyze-sql-without-a-connection.md)). The catalog fetchers read every declared constraint, with no filter on validated, enforced or deferrable.
- What a constraint means still varies by dialect, and that is still modelled. A SQLite PRIMARY KEY does not make its columns NOT NULL (`primary_key_not_null`). A CHECK proves only in the shapes sqlassert reads.
- Whether a constraint applies at all is also still checked. A dbt contract constraint counts only when the contract is enforced and the model is materialized as a table, because otherwise dbt never declares it. A Postgres table that other tables inherit from keeps its columns only, because it returns its children's rows too.
- Issue 83 tracks bringing back a way to turn off trust for particular constraint sources.
