# Equal and fixing comparisons

Extends [ADR 0007](0007-exact-comparisons-assume-values-in-range.md). Code: `exact_comparison` and `fixes` in `sqlassert/rules/value_typing.py`, facts in the dialect's cast table, `DialectSemantics.casts` ([ADR 0011](0011-builtin-properties-are-functions-of-their-arguments.md)).

## The question

A join `m JOIN o ON m.k = o.k`, with `m.k` unique, is MANY TO ONE when no `o` row can match two `m` rows. `WHERE` and `ON` keep only the rows where the equality is TRUE, so the only question is what a TRUE `a = b` lets us conclude. Before this ADR sqlassert asked one symmetric question of every equality, and refused `date_col = timestamp_col`, although the engine compares it exactly.

## Examples

Each is a join `m JOIN o ON m.k = o.k`, `m.k` unique: can one `o` row match two `m` rows?

1. **`INT = INT`.** `m.k` is `{1, 2}`, `o.k` is 1: only 1 matches. One match.
2. **`INT = BIGINT`.** The engine casts the INT to a BIGINT: 1 stays 1, 2 stays 2. One match.
3. **`DATE = TIMESTAMP`.** The engine casts the DATE to its midnight: `{2024-01-01, 2024-01-02}` becomes `{2024-01-01 00:00, 2024-01-02 00:00}`. `o.k = 2024-01-01 00:00` matches the first only; `2024-01-01 10:00` matches none. Different dates are different midnights, so at most one match.
4. **`BIGINT = DOUBLE`.** The engine casts the BIGINT to a DOUBLE: past 2^53 two BIGINTs become one DOUBLE. `m.k` is `{9007199254740992, 9007199254740993}`, both `9007199254740992.0`, and one `o` row matches both.
5. **`VARCHAR = INT`.** The engine casts the text to a number: `'1'` and `'01'` both become 1, so `o.n = 1` matches both.
6. **`TIMESTAMP = TIMESTAMPTZ`.** The engine reads the TIMESTAMP as local time. The day clocks jump forward, `02:30` does not exist and is read as `03:30`: two `m` rows, one instant, one `o` row matches both.
7. **MySQL `VARCHAR = VARCHAR`.** The default collation ignores case: `'a' = 'A'` is TRUE, so `o.code = 'a'` matches both of `{'a', 'A'}`, with no cast at all.

Every failure is two different `m` values the comparison treats as equal: a cast merges them (4, 5, 6), or the comparison itself does (7).

## Two terms

- **`a = b` is equal**: a TRUE comparison means `a` and `b` are the same value. Any fact about `b` (its domain, its Equality Group, the values a foreign key covers) is one about `a`.
- **`a = b` fixes `a`**: once `b`'s value is known, at most one value of `a` makes it TRUE. That is all a join key needs: an `o` row matches at most one `m` row.

Equal implies fixes, not the other way round.

## Three kinds of cast

The engine compares `a = b` by casting both sides to one common type and comparing there. Each side's cast is one of three kinds:

| Kind | What happens to values | Examples |
|---|---|---|
| **Widening** (a smaller domain into a larger one) | unchanged | no cast, INT → BIGINT, DECIMAL(10,2) → DECIMAL(12,4), TIMESTAMP(3) → TIMESTAMP(6) |
| **Injective, value changes** | different values stay different, but each becomes another | DATE → TIMESTAMP (adds 00:00) |
| **Lossy** (not injective) | two values become one | BIGINT → DOUBLE, `'01'` → 1, TIMESTAMP → TIMESTAMPTZ |

## The rules

1. **Both sides widen** → equal.
2. **Both sides injective, at least one changing its value** → each side fixes the other; not equal. This is `DATE = TIMESTAMP`.
3. **A side's cast is lossy** → that side is not fixed.

For all three, the common type must compare by identity: MySQL's `'a' = 'A'` and `-0.0 = 0.0` fail with no cast.

What is general and what is the dialect's: the three rules are general. Which common type the engine casts a pair to, and which kind each cast is, is a dialect fact.

Rule 2 needs its own word. Refusing it leaves the join UNKNOWN; calling it equal would move a DATE's domain `{2024-01-01}` onto a TIMESTAMP, which is wrong.

## What does not matter for fixing

- **A cast that raises or gives NULL** only removes matches, and "at most one" survives fewer matches. `casts_raise` stays a NULL-reasoning fact.
- **A session setting the cast reads**: `DATE → TIMESTAMPTZ` takes the session time zone, but two dates are two different midnights in every zone.
- **Overflow**: values stay in range (ADR 0007).

## Who asks which

- `exact_comparison(left, right)`, equal: Equality Groups, value domains, foreign-key coverage through a semi join, rewrites that substitute one column for another, the Lossy comparison Hazard, and the coalesced key of a FULL join.
- `fixes(bound, value)`, fixes: join key binding, Functional Dependencies, pinning a column to a constant.

## The dialect facts

Widenings are what `exact_comparison` already admits (ADR 0007), plus one general fact: a date or time type's precision parameter does not change its comparison type, so `TIMESTAMP(3)` and `TIMESTAMP(6)` are one type in every dialect.

Which kind each cast is now comes from one cast table per dialect, `DialectSemantics.casts` ([ADR 0011](0011-builtin-properties-are-functions-of-their-arguments.md)), which an explicit CAST asks too. A comparison asks it for the side it casts: the narrower within a family, else the earlier of date, timestamp, zoned timestamp (or of integer, decimal, float), and text beside anything else. Injective ones in comparisons are all a DATE to its midnight, the table's `("date", "timestamp")` and `("date", "timestamptz")` entries. Each is certified as `cast(date->timestamp)=injective`: distinct dates stay distinct, the date equals its midnight, and does not equal a later time that day (which an engine casting the timestamp down to a DATE would match). Probed on DuckDB; tentative from memory elsewhere. A target that keeps the zone does not compare by identity, so it fixes nothing whatever the table says.

| Dialect | DATE is cast injectively to | Not, and why |
|---|---|---|
| DuckDB | TIMESTAMP, TIMESTAMP WITH TIME ZONE (probed) | |
| Postgres | timestamp, timestamptz | |
| MySQL | DATETIME | TIMESTAMP: compared as a local DATETIME, and the fall-back hour gives two instants one local time |
| Snowflake | TIMESTAMP_NTZ (TIMESTAMP and DATETIME by default) | TIMESTAMP_TZ: keeps the zone |
| BigQuery | DATETIME | |
| Databricks, Spark | TIMESTAMP, TIMESTAMP_NTZ | |
| Redshift | TIMESTAMP, TIMESTAMPTZ | |
| Trino | TIMESTAMP(p) | TIMESTAMP WITH TIME ZONE: keeps the zone |
| Hive | TIMESTAMP | |
| Oracle | TIMESTAMP (the DATE's time of day kept) | TIMESTAMP WITH TIME ZONE: keeps the zone |
| ClickHouse | DateTime, DateTime64 | |
| SQLite | none: no date type | |

Not modelled, though sound: a side that is fixed while the other is not (an integer of at most 32 bits beside a DOUBLE; a number, date or UUID beside text; a DATE beside a zone-keeping timestamp). `fixes` would carry them with a one-way fact; no real query has needed one yet.
