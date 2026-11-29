# 84. ClickHouse key semantics: ORDER BY, table engines and FINAL

- **State:** not planned
- **Priority:** P4 (not planned): A ClickHouse PRIMARY KEY proves uniqueness it never promises, but no user has reported it. It is kept as is for now.
- **Theme:** soundness
- **Created:** 2026-11-29
- **Source:** the removal of per-dialect enforcement (ADR 0012)

## The case

sqlassert reads a ClickHouse `PRIMARY KEY` as a Unique Set, as it does in
every dialect (ADR 0012). In ClickHouse that is wrong for a reason that has
nothing to do with enforcement: the clause names no uniqueness claim at all.

- `PRIMARY KEY` is the sparse index, the columns kept in RAM to skip
  granules in a `WHERE`. It must be a prefix of `ORDER BY`, or equal to it.
- `ORDER BY` is the sorting key. It also defines row identity for the
  engines that merge rows.
- A plain `MergeTree` never deduplicates, so it keeps any number of rows per
  key.
- `ReplacingMergeTree`, `CollapsingMergeTree`, `VersionedCollapsingMergeTree`,
  `SummingMergeTree` and `AggregatingMergeTree` merge rows whose full
  `ORDER BY` tuple is equal. They do this only during background merges,
  which run at no fixed time, and within one partition (`PARTITION BY`).
  So a plain read can see duplicates.
- `SELECT ... FINAL` merges at read time and yields one row per `ORDER BY`
  key per partition. Partitions are not merged with each other unless a
  setting asks for it.

The SQL already expresses each of these. The table below shows what each
case would prove:

```sql
CREATE TABLE user_events (tenant_id UInt32, user_id UInt32, event_id UUID, updated_at DateTime)
ENGINE = ReplacingMergeTree(updated_at)
PRIMARY KEY (tenant_id, user_id)
ORDER BY (tenant_id, user_id, event_id);
```

| Read | Unique Set today | Correct |
|---|---|---|
| `FROM user_events` | `(tenant_id, user_id)` | none |
| `FROM user_events FINAL` | `(tenant_id, user_id)` | `(tenant_id, user_id, event_id)`, if the partition key is a function of it |

## Ideally

- A ClickHouse `PRIMARY KEY` states no Unique Set, in any engine.
- A replacing, collapsing, summing or aggregating engine, read with `FINAL`,
  gives a Unique Set over its `ORDER BY` columns. Within each partition the
  set is unique, so it is unique for the whole table only when the
  `PARTITION BY` expression is a function of the `ORDER BY` columns, or when
  the table has no partition key. Otherwise add the partition columns, or
  state nothing.
- Without `FINAL`, no engine gives a Unique Set.
- The facts are probed on ClickHouse like the others (`scripts/certify_dialects.py`).
  Facts not yet probed are recorded tentative.

## Notes

- `FINAL` belongs to a table reference, so it must be lowered per source,
  not per table.
- Collapsing engines also drop rows whose sign cancels out. That narrows
  the set of rows but never adds duplicates.
