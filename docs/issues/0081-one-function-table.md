# 81. One function table: each function's typing and properties, decided for every dialect

- **State:** open (design settled 2026-11-29, the table's layout still being tuned; phase 1 next)
- **Priority:** P2: Functions with no result type are the largest source of `unknown-function` warnings in the public dbt audits (699 warnings, 40 functions), and nothing stops a Builtin from being added without a type in any dialect (`floor` today).
- **Theme:** dialects
- **Created:** 2026-11-28
- **Source:** M11 public dbt audits; follows [80](done/0080-builtin-properties-as-functions-and-one-cast-table.md) and [ADR 0011](../adr/0011-builtin-properties-are-functions-of-their-arguments.md)

A large refactoring. Replace the six places that each know part of a
function with one function table: one row per SQLGlot node, giving its
properties and its result type in every dialect, as data in a small cell
language; code only for the vocabulary the cells use. A test makes every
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

Code is the vocabulary; data is the decisions. Every fact about one
function is a cell in a matrix; Python holds no per-function entries.

- `functions/table.py`: the matrix, as literal Python data (`# fmt: off`),
  one row per SQLGlot node (`Anonymous:<name>` for one SQLGlot does not
  know), one column per dialect, cells written in the cell language below.
  A Python module rather than TSV, YAML or Markdown: comments sit beside
  the cells they argue (today's "Tentative, from its docs" notes), import
  loads it with no package-data plumbing, ty and ruff see it. A `--fix`
  command realigns the columns.
- `functions/vocabulary.py`: the property functions (today's `_sum`,
  `_product`, `_division`, `_cast`, plus `strict`, `strict/checked`,
  `conservative`, `skips-null`, ...) and the typing forms. Property
  functions stay code: they read literals (`* 2`) and the cast table.
- `functions/load.py`: parses one dialect's column into Builtins, cached per
  dialect (`@cache`): only the dialect being analyzed is ever parsed. About
  2 ms per dialect (a cell 0.3 µs, a type name through
  `exp.DataType.build` 15 µs; `import sqlglot` is 224 ms), and cheaper than
  today, which builds a type name at every lowered call site.
- The Markdown function × dialect table (docs site) is generated from the
  matrix, never edited.

A row: the node, its signatures (argument keys and arity, `*` for a list),
its properties, an example call, then one cell per dialect:

```python
# fmt: off
DIALECTS = ("duckdb", "postgres", "mysql", "bigquery", ...)
ROWS = (
    # node    args            properties        example        duckdb     postgres                   mysql  bigquery
    ("Floor", "this",         "strict/checked", "floor(1.5)",  "=0",      "int:DOUBLE PRECISION ~0", "~0",  "int:FLOAT64 ~0", ...),
    ("Lower", "this",         "strict",         "lower('A')",  "VARCHAR", "TEXT",                    "x",   "=0", ...),
    ("Concat", "expressions*", "per-dialect",   "concat('a')", "VARCHAR;skips-null", "TEXT;skips-null", "?;strict", "=0;strict", ...),
)
```

The cell language (typing, then optionally `;` and a property function):

| Cell | Meaning |
|---|---|
| `FLOAT64` | a fixed type, in the dialect's spelling (as its type function names it) |
| `=0` | argument 0's type, parameters kept (`abs`, `upper`) |
| `~0` | argument 0's family, parameters dropped |
| `int:FLOAT64 ~0` | by the argument's family, with a fallback |
| `promoted`, `common`, `target` | arithmetic; NULLIF, greatest, least, CASE; CAST |
| `-` | absent: no SQL in the dialect parses to the node |
| `?` | undecided (target 5) |
| `x` | unmodelled: exists, not modelled, with a reason |

- **Keyed by node, not by a name of our own.** SQLGlot already turns each
  dialect's spelling into a node; a name of our own depends on the dialect
  (`sha256` is `SHA2` in DuckDB, `SHA2Digest` in Postgres; Redshift's
  `datediff` is `TsOrDsDiff`), so keying by it would mean a per-dialect
  name-to-node map, SQLGlot again. One node that is two functions is told
  apart by signatures, on argument keys and arity: keys are semantic, so
  `StrToDate`'s argument order is already normalized, and `Date(ts)` and
  `Date(y, m, d)` differ in arity. The node's display name is a label only.
- **The example** is a call in DuckDB spelling (today's
  `_RESULT_TYPE_CALLS`). A test parses it in every dialect whose cell is
  not `-` and checks it is the row's node: a SQLGlot upgrade that moves a
  function out of `Anonymous`, or into another node, fails there. It is
  also the certifier's starting call.
- **Properties: one property function per row**, reading `DialectSemantics`
  flags (`checked_arithmetic`, `casts_raise`, `empty_string_is_null`) as
  today. A row whose properties differ by dialect beyond the flags (the
  ~6 of `concat`, `concat_ws`, `||`, `greatest`, `least`, `[]`) says
  `per-dialect`, and then every one of its cells must carry `;property`:
  the loader enforces it, so no dialect inherits a property silently.
- **Typing: every dialect decided in its own cell.** No default, no
  complement sets (`ALL - {...}`), no inheritance: a new dialect is a new
  column, every cell of it to fill.
- `~` drops parameters (precision, scale, length) because
  `floor(DECIMAL(10,2))` is not `DECIMAL(10,2)` (DuckDB's scale changes;
  Postgres gives an unscaled `numeric`), and the cast table reads scale.
  `=` keeps them wherever we believe the function keeps its argument's
  type, in every dialect alike, tentative or probed (AGENTS.md, "Tentative
  dialect facts are true"); the grid prober checks the full type name,
  parameters included.
- **Load-time validation**, for every dialect in a test and for the one in
  use at load: every node exists in `sqlglot.exp`; every cell parses; every
  type name builds with SQLGlot for its dialect and has a family; every
  argument index is in range; each row has exactly one cell per dialect, and
  the dialects are exactly `MODELLED_DIALECTS`. That gives back most of
  what typed Python would catch.
- A function the vocabulary cannot say is `x`, or the vocabulary grows a
  word (`scale_from(1)` for `round(numeric, k)`): the vocabulary is the one
  place the table extends.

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
function. An unmodelled function (`x`) is such a call, untyped, warning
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
`concat`, `concat_ws`, `greatest`, `subscript_strict`; they become cells.
Kept, read by the property functions: `checked_arithmetic`,
`checked_division`, `casts`, `text_is_binary`, `empty_string_is_null`,
literal types.

### 5. A completeness test and an undecided ratchet: the guarantee

Every row has a cell for every dialect in `_SEMANTICS` (13), checked at
load. That forces naming, not deciding, so `?` (undecided) is kept apart
from `x` (looked at, not modelled, with a reason): a test pins the number
of `?` cells, and the number may only fall. The docs table and the audit
show them. A new dialect is a column of `?`, filled under the ratchet.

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

The typing probe doubles as a generator (phase 3): over the grid it
proposes each runnable engine's cell (DuckDB, SQLite, Postgres, MySQL,
Trino, Spark), so only the warehouses without one are decided by hand,
from their docs. A cell from docs claims as much as a probed one: CI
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
matrix, with each cell's provenance status. The audit report gets an
"unknown functions by count" section that orders what to add next.

## Edge cases

- One SQLGlot node, different functions: `StrToDate` is BigQuery's
  `parse_date(fmt, s)` and Postgres's `to_date(s, fmt)`; `Date` is both
  `date(ts)` and `date(y, m, d)`. Signatures match on keys and arity.
- One function, different nodes per dialect (`sha256`, `datediff`): a row
  per node, `-` where the dialect parses the function to the other.
- Parameterized result types: `round(numeric, k)` has scale k; `concat` of
  `varchar(n)` has no claimed length, `DECIMAL + DECIMAL` no claimed
  precision. A typing returns a family with unknown parameters, never a
  guess (`~`).
- A result type finer than the family: ClickHouse's `abs(Int32)` is a
  `UInt32`. A family map cannot say it, so the cell is `x`.
- A dialect whose properties a flag does not capture (Trino's `concat`,
  whose ARRAY overload is NULL for a NULL array): its `;property` states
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

1. Vocabulary, loader and matrix, made mechanically: a one-off script
   writes the matrix from today's data (`result_types` to fixed types,
   `argument_result_types` to `=`/family maps, the Builtins' properties to
   property functions, everything else `?`). A throwaway test checks old
   and new code give the same typing for every node, dialect and sample
   argument family; then the old fields, `ArgumentTyping` and
   `OpaquePureFunction` typing go (no shims). Gate: every `.sqltest`
   unchanged.
2. `Call` absorbs `OpaquePureFunction` (target 3), arm by arm. Gate: every
   `.sqltest` unchanged.
3. The ratchet, the example-parse test, and the typing half of the grid
   prober as a generator: decide the `?` cells, runnable engines from the
   generator, warehouses from docs, filling the `floor`/`ceil`/`round`/
   `concat`/`greatest` type gaps. Phases 1-3 deliver the guarantee.
4. The rest of the grid certifier (reflects, respects) and the provenance
   restructure. Verification, not the guarantee: judged on its own after
   phase 3 lands.
5. The audit's backlog functions, about 25, in batches: rows.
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
| `functions/` vocabulary, cell parser, loader, validation | | +350 |
| `functions/table.py`: 109 rows × 13 cells, with comments | | +200-300 |
| Ratchet, example-parse tests, docs generator, `--fix` | | +180 |
| Grid prober, generator and type fixtures (phases 3-4) | | +330 |
| Added | | about +1,060-1,160 |
| Net, refactor only | | about 0 |
| Phase 5: ~25 functions (rows) | | +25-50 |
| Phase 5: `.sqltest` cases | | +400-500 |
| `docs/dialect-provenance.json` (generated) | 1,413 function-fact lines | likely −500 to −800 |

As data, the 1,400 decisions cost about as much as the code they replace;
written as Python entries they were +700-900.

## Decisions (2026-11-29)

- Keyed by SQLGlot node, with signatures on keys and arity; the name is a
  label. An example per row, checked to parse to the node (target 1).
- No `follows_standard`, defaults or complement sets: every dialect is a
  cell; properties are one property function per row reading
  `DialectSemantics`, or `per-dialect` with a property in every cell
  (target 1).
- The table is data: a Python matrix of cells in a small language, the
  vocabulary in code, parsed per dialect on first use; the Markdown is
  generated (target 1).
- `~` (family, parameters dropped) and `=` (type, parameters kept) replace
  `same_as`.
- `Call` absorbs `OpaquePureFunction`; purity is the `Call` /
  `OpaqueExpression` split, not a flag (target 3).
- CAST's target is captured in a per-site Builtin, not an argument of kind
  type (target 2).
- `?` (undecided) apart from `x` (unmodelled), under a ratchet (target 5).
- Phase 1 is mechanical and checked against the old code; the typing probe
  is a generator in phase 3.
- Provenance: one record per function × dialect, status the weakest over
  its claimed families, the families listed (target 6).
- Value fixtures in the certifier, keyed by `ir.TypeFamily` (target 6).
- Named "function table", not "catalog".

## Open questions

- The matrix's layout (target 1) is still being tuned: row width (13
  dialect columns plus four), where an `x` cell's reason
  lives so the docs generator can read it.
