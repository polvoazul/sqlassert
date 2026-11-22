# What a Rewrite preserves

A Rewrite that `suggest` offers preserves the program's rows as a multiset: the same rows, each as many times, on every database the schema allows. That is what its Proof shows. A plain Rewrite also keeps every output column's name and type and raises no error the original did not. A Rewrite with Caveat may change an output column's type, precision, overflow or name, and its message names the column and the risk. Code: `sqlassert/rewrites.py`.

Names. An aliased select item keeps its name. An unaliased item whose text changes (`max(x)` becoming `x`) takes the engine's name for its new text. sqlassert does not model the names engines generate, which differ per dialect (DuckDB `max(x)`, Postgres `max`, BigQuery `f0_`), so it cannot add an alias that keeps the old name. The Rewrite is still offered, with a caveat telling the user to rename by hand whatever reads the old name, even where an outer query does and the edit therefore breaks that reference.

Types and precision. sqlassert has no result-type model per dialect, so a change of type or precision (`sum(x)` of an INTEGER is a HUGEINT in DuckDB, `x` an INTEGER; `avg(b)` of a BIGINT is a DOUBLE that may round, `b` is exact; `sum(x) + 1` may overflow as `x + 1`) is always a caveat, never a refusal. That holds even where the value reaches a condition and so may change which rows pass: `HAVING avg(d) = ...`, `d` a DECIMAL, moved into WHERE. It is the one case where a Rewrite with Caveat may not keep the rows. It is rare and accepted, and the caveat says WHERE may keep other rows or fail. This follows [ADR 0008](0008-best-effort-on-sql-the-user-should-fix.md): best effort, never silent. A replacement whose value differs for another reason (`sum` of a BOOLEAN counts it) or whose type is unknown is no Rewrite.

## Consequences

- The plain/caveat split is the user's signal: a plain Rewrite can be applied without reading further; a Rewrite with Caveat needs its message read.
- The equivalence tests (`tests/test_suggest_rewrites.py`, `differing_instance`) compare rows as multisets only. Whether they should also compare column names and types, so that a plain Rewrite's stronger promise is tested too, is open and not decided here.
