# 81. One function table: each function's typing and properties, decided for every dialect

- **State:** done (2026-11-29)
- **Priority:** P2: Functions with no result type are the largest source of `unknown-function` warnings in the public dbt audits (699 warnings, 40 functions), and nothing stops a Builtin from being added without a type in any dialect (`floor` today).
- **Theme:** dialects
- **Created:** 2026-11-28
- **Source:** M11 public dbt audits; follows [80](0080-builtin-properties-as-functions-and-one-cast-table.md) and [ADR 0011](../../adr/0011-builtin-properties-are-functions-of-their-arguments.md)

A large refactoring. Replace the six places that each know part of a
function with one function table: one entry per SQLGlot node, giving its
properties and, in a required keyword per dialect, its result type; code
only for the small vocabulary the entries use. The type checker makes every
dialect decided explicitly, and probes are generated over a grid of
argument types.

"Function table", not "function catalog": in `CONTEXT.md` a catalog is the
database's (`analyze_database`, Knowledge from a catalog). The name follows
the cast table's.

## The problem

`floor` is a Builtin (strict, total where arithmetic is checked, registered
in `ir/convert/builtins.py`), but no dialect gives it a result type, so
`floor(x)` is untyped and an equality over it binds nothing: 89
`unknown-function` warnings in one audited project. BigQuery's comment in
`dialects.py` even says "`floor` and the like of an INT64 are a FLOAT64",
with no entry after it. Nothing caught this, because what sqlassert knows of
one function is spread over places that do not know of each other:

| What | Where |
|---|---|
| Properties (strict, total, respects, reflects) | `ir/convert/builtins.dialect_builtins`, about 20 SQLGlot nodes, one rule for every dialect plus switches |
| Per-dialect switches for those properties | `DialectSemantics.pipes`, `concat`, `concat_ws`, `greatest`, `subscript_strict`, `hash_functions` |
| A fixed result type | `DialectSemantics.result_types`, a hand-written list per dialect, keyed by node name |
| A result type that follows an argument's | `DialectSemantics.argument_result_types`, lowered to `Call.typed_by` / `ir.ArgumentTyping` |
| Arithmetic, NULLIF and CAST types | `rules/value_typing._arithmetic_typing`, `_common_typing`, `IrParser._cast_typing` |
| Probe inputs | `scripts/certify_dialects.py`: `_SHAPES`, `_total_flag`, `_RESULT_TYPE_CALLS`, `_ARGUMENT_RESULT_CALLS`, `_ARGUMENT_VALUES`, `_KEPT_VALUES` |

Two IR nodes overlap too: a function can be typed without being a Builtin
(`OpaquePureFunction` with a typing) and a Builtin without a type (`floor`).

What is guaranteed today: every fact a dialect claims has a provenance
(`test_every_fact_has_a_provenance`); DuckDB and SQLite pass every probe on
each test run; a missing entry is sound (untyped, warns `unknown-function`).
What is not: completeness across dialects (the `result_types` lists drift:
`Abs`/`Sign` in some dialects, not others), across argument types
(`("*", "=")` hides BigQuery's INT64 to FLOAT64), and the per-dialect truth of
a property written once for all dialects (probed only on DuckDB and SQLite).

Scale: 109 SQLGlot nodes are known today, 43 as Builtins and 80 through
`result_types` / `argument_result_types`, 14 in both. Deciding all of them
in 13 dialects is about 1,400 decisions.

### Unknown functions in the public dbt audits

From `tmp/vendor-facts/analyze/*` (warnings, not distinct calls):
`floor` 89, `to_seconds` 83, `timezone` 81, `json_array_length` 81,
`round` 81, `timestamp` 59, `date` 44, `concat` 31, `date_add` 27,
`str_to_date`/`str_to_time` (SQLGlot's names for `parse_date`, `strptime`,
`to_date`) 24, `timestamp_trunc` 18, `json_extract_array` 10, `date_sub` 9,
`date_part` 8, `to_base64` 7, `safe_divide` 6, `st_area` 6, `split` 4,
`seq4` 4, `st_intersects` 4, `now` 3, and about 20 more with one or two each
(`least`, `greatest`, `extract`, `struct`, `array`, `array_to_string`,
`json_format`, `try_strptime`, `yearweek`, `is_nan`, `array_size`, ...).

## The target

### 1. A function table, `sqlassert/functions/`

Code is the vocabulary; entries are the decisions. One `Function` entry per
SQLGlot node (`Anonymous:<name>` for one SQLGlot does not know), one
keyword per dialect, one line each:

```python
Function(exp.Floor, STRICT_CHECKED, signatures=[("this",)], example="floor(1.5)",
    duckdb=keep(0),
    postgres=on_arg(0, {INT: "DOUBLE PRECISION"}, otherwise=family(0)),
    mysql=family(0),
    bigquery=on_arg(0, {INT: "FLOAT64"}, otherwise=family(0)),
    sqlite=unmodelled(Reason.STORAGE_CLASS),
    ...)
```

- **Every dialect is a required keyword.** A missing one is a ty error
  (and a `TypeError` at import), so completeness is checked by the type
  checker before any test runs. No defaults, no complement sets
  (`ALL - {...}`), no inheritance: a new dialect is a new required keyword,
  an error in every entry until each is decided. Names, not positions: no
  cell can land in the wrong dialect's column.
- **The typing primitives name every argument index; no hidden defaults.**
  The vocabulary is these primitives only:

  | Typing | Meaning |
  |---|---|
  | `"FLOAT64"` | a fixed type, in the dialect's spelling (as its type function names it): the only strings |
  | `keep(i)` | exactly argument i's type, parameters included (`abs`, `upper`) |
  | `family(i)` | argument i's base type with its parameters dropped: `DECIMAL(10,2)` gives `DECIMAL`, `BIGINT` stays `BIGINT` (a `ValueTyping` needs a type name, and an integer's width matters to `_widest_integer`), never "some integer" |
  | `on_arg(i, {INT: ..., DECIMAL: ...}, otherwise=...)` | branch on argument i's family; each value a typing or a type name, so branches nest (`date + integer` and `date + interval` in Postgres); `otherwise` a required keyword (no `ANY`/`ELSE`/`_` key), so a missing fallback is a ty error |
  | `on_literal(key, {"epoch": ..., ...}, otherwise=...)` | branch on a literal argument's value, or SQLGlot's `unit`: `extract(epoch FROM ts)` is a DOUBLE PRECISION in Postgres, `extract(year ...)` a NUMERIC; MySQL's `str_to_date` by its format; ClickHouse's `date_trunc` by its unit |
  | `common(i, j, ...)` | the type the arguments share, the widest among integers, a string literal taking its neighbour's type (today's `_common_typing`) |
  | `target` | a CAST's target |
  | `ABSENT` | no SQL in the dialect parses to the node |
  | `UNDECIDED` | not yet decided (target 5) |
  | `unmodelled(Reason.X)` | exists, not modelled, or no type in one branch; the `Reason` enum's value is the text the docs and explanations show |

  Family keys (`INT`, `DECIMAL`, `TEXT`, ...) are `ir.TypeFamily` values,
  checked by ty. `TypeFamily` grows interval, bytes, json, array, struct
  and geography so `on_arg` can branch on them (Postgres's
  `date + interval`, BigQuery's `md5` of BYTES); the cast table simply has
  no entries for them. A composite result (`split(s, ',')` is an
  `ARRAY<STRING>`, `xs[1]` an element, `json_extract_array`) is
  `unmodelled`: `ValueTyping` has no composite types; an `element(i)`
  primitive may come later.
- **Shorthands are constants at the top of the file**, built from the
  primitives, never new primitives. Arithmetic is one:

  ```python
  PROMOTED = on_arg(0, {
      FLOAT: family(0),
      DECIMAL: on_arg(1, {FLOAT: family(1)}, otherwise=family(0)),
      INT: on_arg(1, {FLOAT: family(1), DECIMAL: family(1), INT: common(0, 1)}, otherwise=unmodelled(Reason.NOT_A_NUMBER)),
  }, otherwise=unmodelled(Reason.NOT_A_NUMBER))
  POSTGRES_MATH = on_arg(0, {INT: "DOUBLE PRECISION", FLOAT: "DOUBLE PRECISION"}, otherwise=family(0))  # ln, exp, sqrt, sign
  ```

  A keyword that uses one names it explicitly, so a shorthand is no
  inheritance; changing it changes every use, which is its point. One
  holding a type name is spelled for one dialect and named for it.
- **Purity is decided per entry.** An entry marked `VOLATILE` (`now()`,
  `current_date`, `current_timestamp`, `random()`) has a type but is no
  function of its arguments: it lowers to an `OpaqueExpression` carrying
  the type (which already has a `typing` field), never to a `Call`.
- **One file, vocabulary first.** `functions/table.py` opens with a section
  defining the primitives (`keep`, `family`, `on_arg`, `on_literal`,
  `common`, `unmodelled`, `Reason`, the property functions), each with a
  plain docstring, then the shorthand constants, then the entries grouped
  by domain (arithmetic, text, datetime, json, hash, cast). Comments sit
  beside the line they argue (today's "Tentative, from its docs" notes).
- **Property functions stay code**: today's `_sum`, `_product`,
  `_division`, `_cast`, plus `STRICT`, `STRICT_CHECKED`, `CONSERVATIVE`,
  `SKIPS_NULL`, `ONE_TO_ONE` (one-to-one in its one argument, so it keeps
  keys: `to_base64`, `unix_seconds`, `timestamp(date)`), ...; they read
  literals (`* 2`) and the cast table.
- **Properties: one property function per entry**, reading
  `DialectSemantics` flags (`checked_arithmetic`, `casts_raise`,
  `empty_string_is_null`) as today. An entry whose properties differ by
  dialect beyond the flags (the ~6 of `concat`, `concat_ws`, `||`,
  `greatest`, `least`, `[]`) gives `PER_DIALECT` instead, and then each
  dialect's keyword pairs its typing with a property function
  (`postgres=("TEXT", SKIPS_NULL)`); ty and the loader enforce the pair in
  every keyword, so no dialect inherits a property silently.
- **Loading** builds one dialect's Builtins from the entries, cached per
  dialect (`@cache`): only the dialect being analyzed is resolved. Type
  names go through `exp.DataType.build` once per dialect (15 µs each; about
  2 ms per dialect; `import sqlglot` is 224 ms), cheaper than today, which
  builds a type name at every lowered call site. Building every entry's
  objects at import is about a millisecond.
- **The Markdown function × dialect table** (docs site) is generated from
  the entries, never edited.
- **Keyed by node, not by a name of our own.** SQLGlot already turns each
  dialect's spelling into a node; a name of our own depends on the dialect
  (`sha256` is `SHA2` in DuckDB, `SHA2Digest` in Postgres; Redshift's
  `datediff` is `TsOrDsDiff`), so keying by it would mean a per-dialect
  name-to-node map, SQLGlot again. One node that is two functions is told
  apart by signatures, on argument keys and arity: keys are semantic, so
  `StrToDate`'s argument order is already normalized, and `Date(ts)` and
  `Date(y, m, d)` differ in arity. The node's display name is a label only.
- **The example** is a call in DuckDB spelling (today's
  `_RESULT_TYPE_CALLS`). A test parses it in every dialect not `ABSENT`
  and checks it is the entry's node: a SQLGlot upgrade that moves a
  function out of `Anonymous`, or into another node, fails there. It is
  also the certifier's starting call.
- `family` drops parameters (precision, scale, length) because
  `floor(DECIMAL(10,2))` is not `DECIMAL(10,2)` (DuckDB's scale changes;
  Postgres gives an unscaled `numeric`), and the cast table reads scale.
  `keep` keeps them wherever we believe the function keeps its argument's
  type, in every dialect alike, tentative or probed (AGENTS.md, "Tentative
  dialect facts are true"); the grid prober checks the full type name,
  parameters included.
- **Validation** at load, for the dialect in use, and in a test for all:
  every type name builds with SQLGlot for its dialect and has a family;
  every argument index is in range of the entry's signatures; the keywords
  are exactly `MODELLED_DIALECTS`. Shapes and missing keywords are ty's.
- A function the vocabulary cannot say is `unmodelled`, or the vocabulary
  grows a word (`scale_from(1)` for `round(numeric, k)`): the vocabulary is
  the one place the table extends.
- Size: about 15 lines an entry, about 1,600 for the 109 nodes. The matrix
  view lives in the generated docs table, not in the source.

### 2. Typing becomes part of the Builtin

`Builtin` gets `typing(arguments) -> (ValueTyping | None, reason)` beside
`properties`, its type names resolved to `ValueTyping`s when the dialect's
column is loaded. `scalar_typing(Call)` calls it, so a type in a proof
explains itself through the rules' `Result`. Deleted: `Call.typing`,
`Call.typed_by`, `ir.ArgumentTyping`, `_arithmetic_typing`, the NULLIF case.

A CAST's target is captured in a Builtin built for that call site, as
`never_total` already builds one for a CAST from JSON: `Call.arguments`
stay `ScalarExpr`s, and no walker learns an argument of kind type. IR nodes
compare by identity (ADR 0002) and rules match Builtins by name, so
per-site instances are safe. This narrows ADR 0011's "the type when the
argument is a type"; ADR 0012 says so.

### 3. `Call` absorbs `OpaquePureFunction`

Every application of a pure function is a `Call`: modelled, or to a
`conservative()` Builtin (strictness and totality unknown, respects
equality in identity arguments only, reflects none) named after the
function. An unmodelled function (`unmodelled(...)`) is such a call, untyped, warning
`unknown-function`, explained as "sqlassert does not model it". A searched
CASE or IF is a Builtin with `common` typing over its result positions,
which is all `OpaquePureFunction.results` said. `OpaquePureFunction` goes.

Purity stays a split between node types, not a flag on `Call`: a `Call` is
a function of its arguments; an `OpaqueExpression` is not (volatile
functions, aggregates, windows, subqueries, unresolved columns). As node
types the split is exhaustive under `match ... assert_never`; a flag would
be a check each rule must remember. Within `Call`, how much is known is
what `CallProperties` say, and needs no flag either.

Each `OpaquePureFunction` match arm (about 18) is checked before it goes:
the walkers on `Call` read properties as facts, the opaque arms take a
cautious default. `nullability._null_with` ("certainly NULL on these
paddings") gives a conservative call no paddings: sound, perhaps less
precise. The `.sqltest` gate says whether anything is lost.

### 4. `DialectSemantics` keeps engine-wide facts only

Out: `result_types`, `argument_result_types`, `hash_functions`, `pipes`,
`concat`, `concat_ws`, `greatest`, `subscript_strict`; they move into entries.
Kept, read by the property functions: `checked_arithmetic`,
`checked_division`, `casts`, `text_is_binary`, `empty_string_is_null`,
literal types.

### 5. A completeness test and an undecided ratchet: the guarantee

Every entry names every dialect in `_SEMANTICS` (13), a required keyword
each, checked by ty and at import. That forces naming, not deciding, so
`UNDECIDED` is kept apart from `unmodelled(Reason.X)` (looked at, not
modelled, with a reason): a test pins the number of `UNDECIDED` keywords,
and the number may only fall. The docs table and the audit show them. A
new dialect is a new keyword, `UNDECIDED` in every entry, filled under the
ratchet.

### 6. Probes generated over a type grid

A fixture table in the certifier, keyed by `ir.TypeFamily`: one literal per
family (integer widths, decimal, double, text, date, timestamp, zoned
timestamp, boolean, bytes) and adversarial value sets (`-0.0`/`0.0`,
`1.0`/`1.00`, `'a'`/`'A'`, equal instants in different zones, `'01'`/`'1'`).
A test fails if a family has no fixture. Fixtures are written once in DuckDB
spelling and transpiled, with per-dialect overrides only where transpiling
fails (as `_DIALECT_SHAPES` does now). Not in `dialects.py`: that is library
code loaded at analysis time, and fixtures are test inputs.

For each function, dialect and argument family:

- typing: `typeof(f(x))` is the predicted type, or the engine rejects the
  call at bind time and none is predicted;
- reflects: `count(distinct x) = count(distinct f(x))` over the adversarial
  set (as the cast probes do now);
- respects: over values of x that compare equal, `count(distinct f(x)) = 1`.

Every typing is hand-kept in its entry, and the probes test it; an AI
agent maintains the entries. The typing probe doubles as a generator
(phase 3): over the grid it proposes edits to each runnable engine's
keyword (DuckDB, SQLite, Postgres, MySQL, Trino, Spark), never a generated
file the entries read, so the warehouses' keywords alone come from their
docs only. A typing from docs claims as much as a probed one: CI
probes for every dialect will catch a wrong fact, and the design relies on
them now (AGENTS.md, "Tentative dialect facts are true").

Provenance: one record per function and dialect. Its status is the weakest
over the families it claims ("probed", with the engine version, only if
every claimed family was probed; else tentative), and it lists the families
probed and those the engine rejected at bind time. The status is
bookkeeping for the user-facing "experimental" warning, never a reason to
claim less. DuckDB and SQLite run in-process; Postgres and MySQL in Docker;
the warehouses are tentative until their CI probes exist.

### 7. Generated docs and an audit backlog

The function × dialect Markdown table on the docs site, generated from the
entries, with each cell's provenance status. The audit report gets an
"unknown functions by count" section that orders what to add next.

## Edge cases

- One SQLGlot node, different functions: `StrToDate` is BigQuery's
  `parse_date(fmt, s)` and Postgres's `to_date(s, fmt)`; `Date` is both
  `date(ts)` and `date(y, m, d)`. Signatures match on keys and arity.
- One function, different nodes per dialect (`sha256`, `datediff`): an
  entry per node, `ABSENT` where the dialect parses the function to the
  other.
- Parameterized result types: `round(numeric, k)` has scale k; `concat` of
  `varchar(n)` has no claimed length, `DECIMAL + DECIMAL` no claimed
  precision. A typing returns a family with unknown parameters, never a
  guess (`family`).
- A result type finer than the family: ClickHouse's `abs(Int32)` is a
  `UInt32`. `on_arg` branches on families only, so it is `unmodelled` there.
- A dialect whose properties a flag does not capture (Trino's `concat`,
  whose ARRAY overload is NULL for a NULL array): its keyword's property states
  what we believe the engine does, never inherited. `conservative` only
  where the engine's behaviour truly varies by argument and the node does
  not tell which (both overloads parse alike), not for a fact merely
  unprobed.
- `unknown-function` stays a lowering warning: the table says statically
  whether the dialect types the node at all. An argument of unknown type
  stays silent.
- BigQuery `floor`/`ceil`/`round`/`trunc` of an INT64 is a FLOAT64, so a key
  through it is lost there: correct, not a regression.
- Out of scope: aggregates (`sum`, `avg` types), window functions, table
  functions.

## Phases

1. Vocabulary, loader and entries, made mechanically: a one-off script
   writes the entries from today's data (`result_types` to fixed types,
   `argument_result_types` to `keep`/`on_arg`, the Builtins' properties to
   property functions, everything else `UNDECIDED`). A throwaway test
   checks old and new code give the same typing for every node, dialect and
   sample argument family; then the old fields, `ArgumentTyping` and
   `OpaquePureFunction` typing go (no shims). Gate: every `.sqltest`
   unchanged.
2. `Call` absorbs `OpaquePureFunction` (target 3), arm by arm. Gate: every
   `.sqltest` unchanged.
3. The ratchet, the example-parse test, and the typing half of the grid
   prober as a generator: decide the `UNDECIDED` keywords, runnable engines
   from the generator, warehouses from docs, filling the `floor`/`ceil`/`round`/
   `concat`/`greatest` type gaps. Phases 1-3 deliver the guarantee.
4. The rest of the grid certifier (reflects, respects) and the provenance
   restructure. Verification, not the guarantee: judged on its own after
   phase 3 lands.
5. The audit's backlog functions, about 25, in batches: entries. The
   vocabulary additions land here, each with the first function that needs
   it: `on_literal` (`extract`, `str_to_date`), the new `TypeFamily` members
   (`date + interval`, BYTES, JSON), `VOLATILE` (`now`, `current_date`) and
   `ONE_TO_ONE` (`to_base64`, `unix_seconds`). Phases 1-4 use only what
   today's data needs: fixed types, `keep`, `family`, `on_arg`, `common`,
   `target`.
6. Generated docs table, audit backlog section, ADR 0012 ("One function
   table", extends ADR 0011; records the per-site CAST Builtin and the
   table as data).

Effort: phases 1-2 about 2-3 days, phase 3 about 2 (the decisions
dominate), phase 4 about 2, phase 5 about 1, phase 6 half a day.

## Codebase impact (estimate)

| Area | Today | Change |
|---|---|---|
| `ir/convert/builtins.py` | 272 | −272 (into the vocabulary) |
| `dialects.py` result-type blocks and function switches | about 250 of 766 | −250 |
| `ir/model.py` (`ArgumentTyping`, `typed_by`, `OpaquePureFunction`, Call typing) | | −70 |
| `ir/convert/value_types.py` (`_result_type`, `_argument_typing`, `_function_key`) | 258 | −50 |
| `ir/convert/expressions.py` builtin lowering | 579 | −40 |
| `rules/` (arithmetic and NULLIF typing, typed_by, opaque arms) | | −90 |
| `scripts/certify_dialects.py` shapes and result-type probes (phase 4) | about 350 of 1,161 | −350 |
| Removed | | about −1,120 |
| Vocabulary, loader, validation | | +270 |
| Entries: 109 nodes × 13 dialect keywords, one line each | | about +1,600 |
| Ratchet, example-parse tests, docs generator | | +160 |
| Grid prober, generator and type fixtures (phases 3-4) | | +330 |
| Added | | about +2,360 |
| Net, refactor only | | about +1,240 |
| Phase 5: ~25 functions (entries) | | about +375 |
| Phase 5: `.sqltest` cases | | +400-500 |
| `docs/dialect-provenance.json` (generated) | 1,413 function-fact lines | likely −500 to −800 |

The growth is the 1,400 decisions, one line each: today most of them are
missing, not made. A one-line-per-dialect entry costs lines (a matrix of
cells was about +250) and buys names over positions, a type-checked
vocabulary and no cell parser.

## Decisions (2026-11-29)

- Keyed by SQLGlot node, with signatures on keys and arity; the name is a
  label. An example per entry, checked to parse to the node (target 1).
- No `follows_standard`, defaults or complement sets: every dialect is a
  required keyword; properties are one property function per entry reading
  `DialectSemantics`, or `PER_DIALECT` with a property in every keyword
  (target 1).
- Layout: function-major Python, one `Function` per node, one line per
  dialect keyword, every keyword required (a missing one is a ty error).
  It supersedes the matrix of string cells and its cell language: no cell
  parser. The file opens with the vocabulary, each word with a docstring;
  the Markdown table is generated (target 1).
- Typing primitives with every argument index explicit: `keep(i)`,
  `family(i)` (base type, parameters dropped), `on_arg(i, {FAMILY: ...},
  otherwise=...)` with `otherwise` required and nesting, `on_literal`,
  `common`, `target`, a plain string for a fixed type, `ABSENT`,
  `UNDECIDED`, `unmodelled(Reason.X)`. They replace `same_as` and
  `by_family`. Shorthands (`PROMOTED`, `POSTGRES_MATH`) are constants at the
  top of the file built from them, never primitives (target 1).
- `TypeFamily` grows interval, bytes, json, array, struct and geography;
  composite results stay `unmodelled`. `VOLATILE` entries lower to a typed
  `OpaqueExpression`. `ONE_TO_ONE` joins the property functions (target 1).
- `Call` absorbs `OpaquePureFunction`; purity is the `Call` /
  `OpaqueExpression` split, not a flag (target 3).
- CAST's target is captured in a per-site Builtin, not an argument of kind
  type (target 2).
- `UNDECIDED` apart from `unmodelled`, under a ratchet (target 5).
- Phase 1 is mechanical and checked against the old code; the typing probe
  is a generator in phase 3.
- Provenance: one record per function × dialect, status the weakest over
  its claimed families, the families listed (target 6).
- Value fixtures in the certifier, keyed by `ir.TypeFamily` (target 6).
- Every typing is hand-kept in its entry, runnable engines included; no
  generated probe lockfile. The probes test the hand-kept entries, and an
  AI agent maintains them, the phase 3 generator proposing edits to the
  entries rather than writing a file of its own (target 6).
- Named "function table", not "catalog".

## Open questions

None.

## Outcome

Done in six phases ([ADR 0013](../../adr/0013-one-function-table.md)): the function table
(`sqlassert/functions/table.py`, 147 entries, every dialect decided, `UNDECIDED` at zero),
typing as part of the Builtin, `Call` absorbing `OpaquePureFunction`, a type grid
of generated probes with one provenance record per function and dialect, the audit's backlog
functions, the generated docs table (`docs/site/functions.md`) and the audit's
"unknown functions by count" section.

What deviated from the plan:

- `ABSENT` was split in two checked claims: `UNREACHABLE` (no SQL of the dialect is the node; a test checks the example is not the node) and `ABSENT` (the engine lacks the function; the certifier's `absent(Node)` probe checks it rejects the call). The probe found about 25 `ABSENT` cells wrong (ClickHouse `TRY_CAST`, `SHA1`, `split`; Trino `date_add`, `ends_with`; MySQL `to_seconds`; Spark `try_divide`, `current_time`; DuckDB `yearweek`, `str_split_regex`), now typed from each engine.
- `Builtin.modelled` exists, only to drive explanations (the `OpaquePureFunction` reasons and `not-modelled` steps).
- A function SQLGlot does not know (`Anonymous:<name>`) stays an `OpaqueExpression`, typed by its fixed result type only.
- A dialect not listed in `dialects.py` (`tsql`) decides nothing, so it loses arithmetic, NULLIF and TRY_CAST typing.
- `on_arity` was added: Postgres `round` and `log` are typed by their number of arguments. `round` is `STRICT_CHECKED` like `floor`, probed. TRY_CAST has CAST's properties, never total.
- `ONE_TO_ONE` became `one_to_one(*families)`, named per function (`to_base64` over bytes, `timestamp` over a date): MySQL showed `timestamp` of an integer merges values. Not `unix_seconds` (it truncates sub-second precision).
- The grid was then run on Postgres 18.6, MySQL 8.4, ClickHouse 26.10, Trino 484 and Spark 4.3 in Docker (DuckDB and SQLite in process). It found wrong typings, all fixed: Postgres `substring`/`overlay`/`reverse` of bytea give bytea, `date + interval` a timestamp without zone, two-argument `log` a numeric; Trino `sign` of a decimal is a decimal(1,0); Spark `abs` and shifts of text or decimals are not their argument's type, `left`/`substring` of binary give binary; MySQL `timestamp` of an integer merges values (hence `one_to_one(...)`); ClickHouse cannot hold a Time with a fraction (its `time -> text` cast entry is gone). The certifier fails fast: only a narrowly matched bind rejection or a missing function is an expected error, every other expected failure is declared by name per dialect, and the type comparison reads each engine's spelling (`timestamp without time zone`, `varchar(5)`).

Follow-ups:

- A composite `ValueTyping` (`split`, `array`, `struct`, `json_extract_array`, element access).
