# One function table

Extends [ADR 0011](0011-builtin-properties-are-functions-of-their-arguments.md). Code: `sqlassert/functions/` (`table.py` the data, `load.py` the loader), `ir.Builtin.typing` in `sqlassert/ir/model.py`. Issue 81.

## The question

What sqlassert knew of one function was spread over six places that did not know of each other: the Builtins' properties, per-dialect switches for them, a fixed result type, a result type that follows an argument, arithmetic and CAST typing, and the certifier's probe inputs. `floor` was a Builtin no dialect gave a result type, so `floor(x)` was untyped in all of them and nothing noticed. A function could be typed without being a Builtin, and a Builtin could have no type.

## Decision

- **The table is data.** `sqlassert/functions/table.py` holds one `Function` per SQLGlot node (`Anonymous:<name>` for one SQLGlot does not know), never one per spelling: SQLGlot already turns each dialect's spelling into a node. An entry has a property function (or `PER_DIALECT`, or `VOLATILE`), its `signatures` (argument keys and arity tell apart one node that is two functions, `date(ts)` and `date(y, m, d)`), an example, and **a required keyword per modelled dialect** giving the result type. A missing keyword is an error for the type checker and at import, so every dialect is decided explicitly. There are no defaults, no complement sets and no inheritance.
- **The typing vocabulary is small and names every argument index:** a string (a fixed type, in the dialect's spelling), `keep(i)`, `family(i)`, `on_arg(i, {family: ...}, otherwise=...)`, `on_literal(key, {...}, otherwise=...)`, `common(...)`, `target`, `ABSENT`, `UNDECIDED`, `unmodelled(Reason.X)`. Shorthands (`PROMOTED` for arithmetic, `POSTGRES_MATH`) are constants built from these, never new primitives.
- **Typing is part of the Builtin.** `Builtin.typing(arguments)` returns a type and a reason; `scalar_typing(Call)` asks it, so a type in a proof explains itself. A CAST's target is captured in a Builtin built for its call site, so `Call.arguments` stay values and no walker learns an argument of kind type. This narrows ADR 0011's "the type when the argument is a type".
- **`Call` absorbs `OpaquePureFunction`.** Every application of a pure function is a `Call`: modelled, or to a `CONSERVATIVE` Builtin named after the function (strictness and totality unknown, respects equality in identity arguments only, reflects none). A searched CASE or IF is a Builtin typed with `common` over its result positions. Purity stays a split between node types, `Call` and `OpaqueExpression`, exhaustive under `assert_never`, not a flag; a `VOLATILE` entry (`now()`, `random()`, `current_date`) has a type but lowers to an `OpaqueExpression` carrying it.
- **`UNDECIDED` is a ratchet.** The type checker forces naming a keyword, not deciding it, so `UNDECIDED` is kept apart from `unmodelled(Reason.X)` (looked at, not modelled, and why), and a test pins the number of `UNDECIDED` keywords; it may only fall. It is zero today.
- **`ABSENT` means no SQL in the dialect parses to the node, or the engine has no such function.** Any type claimed there would be vacuous. A test reads each entry's example as its node in every dialect not `ABSENT`.
- **`Builtin.modelled` only drives explanations.** It is false for a conservative or CASE/IF Builtin, and selects the "sqlassert does not model it" reasons and `not-modelled` cause steps the opaque node had. No rule reads it for a proof.
- **Typings are hand-kept and tested, with no lockfile.** Every keyword is written in the table, DuckDB's proposed by `scripts/propose_typing.py` from the in-process engine. The certifier's grid (one fixture per `ir.TypeFamily`) probes them: `typeof(f(x))`, and, wherever a property function claims `reflects` or `respects`, `count(DISTINCT x) = count(DISTINCT f(x))` over the family's values and `f(x) = f(y)` over values that compare equal. Provenance is one record per function and dialect, as weak as its weakest fact, with the families probed and rejected; the status is bookkeeping for the "experimental" warning, never a reason to claim less. The Markdown function table on the docs site is generated from the entries.

## Consequences

- Adding a function is one entry; adding a dialect is a new required keyword, an error in every entry until each is decided.
- A function with no type warns `unknown-function` where it is written, and `scripts/audit.py` ranks those by count to say what to add next.
- A dialect not listed in `dialects.py` decides nothing: its entries are `UNDECIDED`, so it loses arithmetic, NULLIF and TRY_CAST typing.
- A function whose result is a composite stays `unmodelled`: a `ValueTyping` has no composite type.
