# 80. Builtin properties as functions of their arguments, one cast table per dialect

- **State:** done (2026-11-28)
- **Priority:** P2 (ready): Keys are lost through every cast, in every clause; Fivetran-style staging casts every id, so whole join chains go UNKNOWN in public dbt audits.
- **Theme:** lowering
- **Created:** 2026-11-28
- **Source:** M11 public dbt audits (dbt_stripe, stellar, dbt-ga4); takes over [39](../0039-smaller-lowering-gaps.md)'s cast and multiplication item

Decided in [ADR 0011](../../adr/0011-builtin-properties-are-functions-of-their-arguments.md).

`SELECT CAST(id AS VARCHAR) AS k FROM t` over `id VARCHAR PRIMARY KEY` is
UNKNOWN for UNIQUE(k), and `ON CAST(t.id AS VARCHAR) = f.tid` binds
nothing, while `d_date = ts` (an implicit cast) binds. BigQuery's and
Snowflake's star modifiers leave the select opaque although DuckDB's expand.

## Parts

- [x] **Property functions.** `ir.Builtin` holds a function from argument
  summaries (typing, literal, type literal), result typing and dialect to
  `ir.CallProperties` (per argument strict, total, respects, reflects; a
  reason). Constant flags become constant functions. Generic walkers
  replace `injective_input` and the `exact_numeric` gates in
  `rules/join_cardinality.py` and `rules/uniqueness.py`; `+`/`-` decide
  exactness themselves; `*` by a non-zero literal reflects equality over
  exact numerics; `%` reads its divisor literal for totality.
  Done: `ir.Builtin.properties(arguments, result)`, the dialect bound when
  `dialect_builtins` builds it (`ir/` reads no `DialectSemantics`);
  `Builtin.constant` for fixed flags (it replaces `BuiltinVariadic`).
  `Call.properties` asks it with literals only (NULL reasoning: strict,
  total); `rules/value_typing.call_properties` with derived types, and
  `reflected_operand`/`reflected_column` walk reflecting calls. `/` and `//`
  read their divisor literal as `%` does. Left open:
  - `respects` is computed (arithmetic over exact numbers) but no rule reads
    it: the Functional Dependency gate is still `_identity_inputs` (every
    determinant compared by identity) in `rules/uniqueness.py`. Routing it
    through `respects` needs a respecting-inputs walker over every scalar
    node (Coalesce, SimpleCase, OpaquePureFunction have no property
    function), for little gain: under identity comparison every pure
    function respects equality.
  - A reflecting call's reason reaches a join key's explanation, not a
    projection key's: closure evidence does not record the `down` mapping
    of `_one_to_one`.
- [x] **One cast table.** `DialectSemantics.casts`: widening, injective or
  lossy per pair of type families, family rules plus per-dialect entries,
  in every dialect (tentative where unprobed). `ValueTyping` carries length,
  precision and scale where they decide it. CAST's properties ask the
  table; implicit casts in comparisons ask it through the dialect's
  coercion side; `ValueTyping.casts_to` and `injective_casts` fold in.
  Certifier probes for the pairs.
  Done: `ir.CastTable` (family rules within a family and integer/decimal
  across; `classify(source, target)`, and `compared(a, b)` for the side a
  comparison casts, by a general coercion order), its entries
  `DialectSemantics.casts` as `(family, family, kind)` with
  `("text", "sized text", "widening")` where a short VARCHAR(n) raises or
  ignores its length. `ValueTyping` gained `family`, `length`, `precision`,
  `scale` and the dialect's `casts`. CAST reflects equality when the table
  says widening or injective into a type compared by identity. Probes
  `cast(T->U)=KIND`: certified on DuckDB 2.0.1, tentative elsewhere. Left open:
  - A projection key's UNKNOWN does not say which cast lost it (Part 1's
    open item: closure evidence does not record `_one_to_one`'s mapping).
  - One-way facts (an INT beside a DOUBLE, a number beside text) and a
    comparison whose common type is neither side's (MySQL's DATE beside
    TIMESTAMP, as DATETIME) stay lossy.
  - Decimal precision without parameters (DuckDB's DECIMAL is (18,3)) is
    not claimed per dialect, so such a decimal casts only to itself.
- [x] **Star modifiers in every dialect.** BigQuery, Databricks, Spark and
  ClickHouse `* EXCEPT`/`REPLACE`, Snowflake `* EXCLUDE`/`REPLACE`/`RENAME`
  expand like DuckDB's; `ILIKE`, ClickHouse `APPLY` and `COLUMNS('re')` stay
  opaque.
  Done: `DialectSemantics.star_modifiers` replaces the DuckDB-only gate
  (DuckDB, Snowflake: except/replace/rename; BigQuery, ClickHouse:
  except/replace; Spark, Databricks: except; the rest none), and
  `case_sensitive_names` (ClickHouse, whose EXCEPT ignores a name in another
  case). Facts `star_modifier(KIND)`: probed on DuckDB 2.0.1, ClickHouse
  26.10.3.7, Spark 4.3.0 (by hand); tentative for Snowflake, BigQuery,
  Databricks. A modifier name qualified by a column of the star (Spark's
  struct field `EXCEPT (s.f)`), APPLY and any COLUMNS(...) (DuckDB's too)
  make the select opaque. Overlapping modifiers (Snowflake's REPLACE then
  RENAME of one column) stay opaque, as in DuckDB.

## Done when

The cases above prove in `.sqltest` files for every dialect where the
construct exists, the soundness oracle passes, and the M11 audits rerun.

## Result (2026-11-28)

Full suite 3,438 passed; soundness oracle 3,438 passed. Audit rerun: dbt_stripe
one more MANY TO ONE join, Lina indicators one more test and four more
ONE TO ONE joins; other public repos unchanged. Their remaining UNKNOWNs
are not casts: dbt-ga4's stars read the opaque incremental
`base_ga4__events`, stripe's price-plan joins an opaque relation.
