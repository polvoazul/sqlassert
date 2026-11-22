# Best effort on SQL the user should fix, never silently

Some SQL runs but its meaning is unclear or depends on the engine: a reference to a name that a derived table outputs twice, which DuckDB binds to the first column and other engines reject. sqlassert does not work out each engine's exact reading of such SQL. It takes one simple reading, the same in every dialect, and always warns, saying what to change. Fixing the SQL costs the user one alias and makes it clearer. Modelling every engine's tolerance of it costs dialect flags, rule branches and certifier probes, all spent on SQL nobody should keep. sqlassert puts its effort into the common, well-defined SQL.

The reading prefers to be sure. Where it is cheap to tell when the simple reading may be wrong, the facts it affects are unknown: a reference `k_1` may be the engine's rename of a repeated `k`, so it binds nothing. Where telling is not cheap, the reading stands and may prove, so a false proof is possible on that SQL. That risk is accepted only behind a warning. Best effort is never silent, and it gets no `DialectSemantics` flag.

First case: a reference to a repeated name binds the first column of that name and warns `ambiguous-duplicate-column`; one of the form `<repeated>_<digits>` binds nothing and warns the same.

## Consequences

- A Report can be PROVED with such a warning, since warnings never fail a Report. A pipeline that wants certainty treats them as failures.
- This is not [ADR 0005](0005-analyze-sql-without-a-connection.md)'s case. There, the SQL is fine but information is missing (a table with no `CREATE`), and sqlassert never guesses: those facts are unknown. Here the information is all present and the SQL itself is the problem.
- It amends [ADR 0006](0006-model-only-current-strict-engines.md): SQL the standard rejects but a flavor tolerates gets no flavor-specific meaning, and making it opaque with `unsupported-construct` is one simple reading among others, the right one where nothing simpler is sure.
