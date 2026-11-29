# 83. Flags to distrust declared constraints by source

- **State:** not planned
- **Priority:** P4 (not planned): No user has asked. Every declared constraint is trusted (ADR 0012), and the old opt-out was on by default.
- **Theme:** soundness
- **Created:** 2026-11-29
- **Source:** the removal of `trust_unenforced_keys` and per-dialect enforcement (ADR 0012)

## The case

[ADR 0012](../adr/0012-trust-every-declared-constraint.md) makes every
declared constraint Knowledge. A Snowflake primary key proves uniqueness even
though Snowflake never checks it. So does a Postgres foreign key added
`NOT VALID`, and a dbt contract constraint on an adapter that does not
enforce it. If the data violates one of these, the proof is wrong, and
nothing warns.

Some users may want sqlassert to prove only what the database guarantees.
For example, a team whose warehouse keys are aspirational, or a CI gate that
must not trust anything a load job could break.

## Ideally

One option, not a matrix. It names the sources of constraints whose trust
the user turns off. Possible sources:

- constraints the dialect never enforces (warehouse keys, Trino and
  ClickHouse SQL, SQLite foreign keys);
- constraints marked `NOT ENFORCED`, `NOT VALID` or `DEFERRABLE`;
- constraints read from a catalog, as opposed to written in the SQL;
- dbt contract constraints, and upstream dbt tests, which already have
  `--trust-upstream-tests`.

A distrusted constraint should be left out with one warning that names the
source and the flag that trusts it again. The default stays: trust everything.

## Before building it

- Bring back only the per-dialect facts the chosen sources need, each with
  its probe or documentation (AGENTS.md, "Tentative dialect facts are
  true").
- The SQL and the catalog must still give the same answer for the same
  schema (ADR 0005). The catalog fetchers would then need to report each
  constraint's status (validated, enforced, deferrable), which they no
  longer read.
- Do not bring back a Knowledge and Property Declaration split for this. A
  constraint is either trusted or left out.
