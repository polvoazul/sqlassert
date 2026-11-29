# Agent Guidelines

## No backwards compatibility while in alpha

sqlassert is alpha. Code simplicity wins over compatibility:

- Replace mechanisms outright; do not keep old and new side by side.
- No feature flags, shims, deprecation paths, or fallback branches for old
  behavior. They are an anchor on every later change.
- Delete superseded code, tests, and docs in the same change.

The one contract to keep stable is the user-facing one: the Property Markers
(`/**ASSERT ...**/`, `/**DECLARE ...**/`) and the Properties they introduce.
Internal representation (IR, analysis functions, rules) may change freely.

## Analysis works without a connection

`analyze(sql)` must work from the SQL alone ([ADR 0005](docs/adr/0005-analyze-sql-without-a-connection.md)).
Whenever a connection would have helped (a table with no `CREATE`, an unknown
column type, an ambiguous column), emit a warning Diagnostic saying what is
missing and how to supply it, and treat the affected facts as unknown; never
guess. With a connection (`analyze_database`), resolve it from the catalog. A
connection may only add proofs, never change what the SQL alone proves,
and the same schema gives the same answer from the SQL or the catalog.

## Current, strict engines only

Model each engine's latest release under its default settings, strict modes
on ([ADR 0006](docs/adr/0006-model-only-current-strict-engines.md)). No
older versions, no permissive settings (non-strict `sql_mode`, Spark ANSI
off), and no meaning for SQL the standard rejects but a flavor tolerates
(a column neither grouped nor aggregated): make it opaque and warn
`unsupported-construct`. Simpler code beats supporting outdated SQL.

## Tentative dialect facts are true

Internally, do not hedge about tentative dialect facts (from docs or memory,
not yet probed). Treat them as true when designing, reviewing and
estimating risk. Users are warned that those dialects are experimental;
that is the whole of the hedge. CI probes for every dialect will exist and
will catch a wrong fact: rely on them now, before they exist.

## Best effort on SQL the user should fix, never silently

Ambiguous or engine-dependent SQL (a name a derived table repeats) gets one
simple reading, the same for every dialect, and always a warning saying
what to change ([ADR 0008](docs/adr/0008-best-effort-on-sql-the-user-should-fix.md)).
No per-dialect variants for it. Prefer a sure reading where telling is
cheap (make the doubtful facts unknown); otherwise the reading may prove,
since the warning carries the risk. Never a silent guess. Focus effort on
the common, well-defined SQL.

## Where things are

- Domain language: `CONTEXT.md`. Use its terms; it lists terms to avoid.
- Implementation conventions: `docs/implementation-conventions.md`.
- Rule style: `sqlassert/rules/STYLEGUIDE.md`.
- Functions: `sqlassert/functions/table.py` is the one place a function's
  properties and result type are decided, for every dialect (docs/dialects.md,
  "Function table"; issue 81).
- Test style: SQL cases in `tests/*.sqltest` (format in `tests/sqltest.py`;
  see "Tests" in `docs/implementation-conventions.md`).
- Open work: `docs/issues/` (list in `docs/issues/list.md`). Marketing
  work is in `docs/issues/mkt/`, client work in `docs/issues/pvt/`; both are
  gitignored and never committed. Before opening, working on or closing an
  issue, read `docs/issues/README.md`.
- Architecture decisions: `docs/adr/`.

## Testing workflow

- **On each commit:** run only the focused tests for what changed (the
  `.sqltest` files and test modules it touches) and `ty check sqlassert
  tests`. No full suite, no oracle.

## Before pushing

If user asks for 'quick push' then skip all of these.

- **Tests:** whoever pushes runs the full suite and
  `pytest --soundness-oracle` on everything not yet pushed
  (`git log @{upstream}..HEAD`), fixes any failure with that context,
  commits the fix, runs the checks below, pushes, then updates the local
  issue tracker (`tmp/issue_tracker.yaml`, rebuilt with
  `tmp/build_issue_tracker.py`). 

The repository is public. Before every push, check that nothing private
leaves:

- Client work (paths, project and model names, env vars, commands run on a
  client project) goes only in gitignored places: `docs/issues/pvt/`,
  `docs/issues/mkt/`, `tmp/`. A public issue that comes from client work is
  phrased without client details.
- No outgoing file is under those directories:
  `git diff --name-only @{upstream}..HEAD`.
- No added line or commit message matches a term in
  `docs/issues/pvt/denylist.txt`:
  `git log -p @{upstream}..HEAD | grep -iEf <(grep -v '^#' docs/issues/pvt/denylist.txt)`
  must print nothing. Add a term there whenever a new client name shows up.

On any hit, stop and ask; do not push.
