# Builtin properties are functions of their arguments

Extends [ADR 0009](0009-equal-and-fixing-comparisons.md); extended by [ADR 0013](0013-one-function-table.md). Code: `ir.Builtin` and `ir.CallProperties` in `sqlassert/ir/model.py`, the function table in `sqlassert/functions/table.py`, facts in `DialectSemantics.casts`.

## The question

`SELECT CAST(id AS VARCHAR) AS k FROM t`, with `id VARCHAR PRIMARY KEY`, is unique in `k`. Before this ADR sqlassert said UNKNOWN, while plain `SELECT id AS k` was PROVED, and a join `ON CAST(t.id AS VARCHAR) = f.tid` bound nothing. Yet `d_date = ts`, where the engine casts the DATE itself, bound as a join key (ADR 0009). One fact, "the cast T→U keeps different values different", was answered yes for an implicit cast and no for the same cast written out.

The cause: a Builtin's properties (`strict`, `total`, `injective`) were constants per function. A cast's injectivity depends on its source and target types, so its constant had to be the safe `False`. `+` is injective only over exact numerics, so its type condition leaked into three rule sites as an `exact_numeric` gate beside `injective_input`.

## Two properties keys need

For a scalar `f` from typed inputs to a typed output, each relative to the equality its type compares by:

- **Respects equality**: `a = b` implies `f(a) = f(b)`. Functional Dependencies need it. `upper(x)` under a case-insensitive collation does not.
- **Reflects equality** (injective): `f(a) = f(b)` implies `a = b`. Keys through a projection, `GROUP BY` determinants and join key binding need it ("fixes" in ADR 0009).

Both depend on the arguments' types and on the dialect, never on the function's name alone.

## The decision

1. **A Builtin's properties are a function of its arguments.** It receives one summary per argument (its derived `ValueTyping`, its literal value when constant, the type when the argument is a type, as CAST's target is), the result's typing and the dialect, and returns `CallProperties`: per argument `strict`, `total`, `respects`, `reflects`, and a reason for explanations. A Builtin whose properties really are constant uses a constant function.
2. **The function sees summaries, not subtrees.** Recursion stays in the generic walkers (`determinants`, `strict_inputs`, `total`, the reflecting input of an expression), so each Builtin's function is a few pure lines.
3. **Types come from the rules.** The walkers call property functions where typings are derived (`rules/value_typing.py`), and the reason joins the proof's explanation.
4. **Unknown means false.** An unknown type or literal gives no property beyond the sound defaults.
5. **One cast table per dialect.** `DialectSemantics.casts` classifies each pair of type families with ADR 0009's three kinds: widening (values unchanged), injective (values change, distinct stay distinct), lossy. Family rules cover most pairs (an integer into a wider integer, an integer into a decimal with room, text into unsized text); per-dialect entries cover the rest (Postgres truncates `varchar(n)`). An explicit CAST asks it; so does an implicit cast in a comparison, for the side the engine casts (the narrower within a family, else the earlier of date, timestamp, zoned timestamp or of integer, decimal, float; text beside anything else), the cast's kind being the dialect's. `ValueTyping.casts_to` and `DialectSemantics.injective_casts` fold into it.
6. **No special case in lowering.** A cast to the same type stays an `ir.Call`; its properties say it is the identity, and explanations still show the cast the user wrote.

## Consequences

- `CAST(id AS TEXT)`, `CAST(n AS BIGINT)`, `n * 2`, `CAST(d AS TIMESTAMP)` keep keys and bind join keys wherever they are written: SELECT, ON, WHERE, GROUP BY.
- `%`'s totality reads its divisor literal; `round(x, k)` and `date_trunc` may later read theirs.
- Every cast-table entry is a dialect fact: certified by a probe (`count(distinct x)` against `count(distinct cast(x AS U))` over values chosen to break it), tentative elsewhere until probed.
- Functional Dependencies of computed columns read `respects` (`value_typing.respects_equality`): a pure function of inputs compared by identity respects equality; past that, only where the call's property function says so (arithmetic over floats, a widening CAST) or the node clearly does (IS NULL, AND/OR, comparisons, COALESCE and simple CASE over values that compare alike). `upper` under MySQL's accent-insensitive default collation does not: 'é' = 'e', but upper('é') <> upper('e').
- An UNKNOWN key names the call where the reflecting walk stops, with its property function's reason: `CAST(s AS INT): a cast from VARCHAR to INT may make two values one (text like '01' and '1' becomes one number)`.
- Nullability of an argument is not part of its summary: `total` composes it generically, and no Builtin needs more yet.
