# 78. Read casts that keep a literal's value in CHECK constraints

- **State:** not planned
- **Priority:** P4 (not planned): Rare; a CHECK pinning a date column to listed dates loses its ENUM, nothing becomes unsound.
- **Theme:** lowering
- **Labels:** P4, enumerated-domain, catalog, properties
- **Created:** 2026-11-28
- **Source:** the catalog CHECK constraints work (gap left by reading Postgres's stored forms)

## The case

A CHECK gives an Enumerated Domain only when each value it lists is a
literal, or a literal under a cast that cannot change it (`_check_literal`
in `sqlassert/ir/convert/schema.py`): to unsized text, to an integer type,
or to unsized NUMERIC. Any other cast makes the whole CHECK ignored, with
`ignored-check-constraint`.

That loses a domain from the catalog that the SQL gives:

```sql
CREATE TABLE t (dt DATE CHECK (dt IN ('2020-01-01', '2020-02-01')));
```

Written in the SQL, the values are plain strings and the CHECK proves
`ENUM(dt: ...)`. Postgres stores it as `dt = ANY (ARRAY['2020-01-01'::date,
'2020-02-01'::date])`, so read from the catalog the CHECK is ignored. The SQL
path has the same gap one step over: `CHECK (dt = DATE '2020-01-01')` is a
cast to DATE too.

## Ideally

Accept casts more generally: a cast keeps a literal's value whenever the
literal is already written as the target type prints it back. For DATE that
is a full `YYYY-MM-DD`; `'2020-1-1'::date` (normalized) and `'today'::date`
(evaluated at write time) are not. The same reasoning covers TIMESTAMP,
TIME, BOOLEAN, sized VARCHAR (when the value fits) and DECIMAL(p, s) (when
the value has that scale and fits). One rule, "the cast's output reads back
as the literal", would replace today's per-type list, and both paths would
read the same CHECKs.

The domain's values must still compare with the column's: decide whether a
date domain holds the dates or their text, as the ENUM marker on a DATE
column expects.
