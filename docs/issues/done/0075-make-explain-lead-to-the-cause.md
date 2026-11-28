# 75. Make `--explain` lead to the cause

- **State:** done 2026-11-28
- **Theme:** integrations
- **Created:** 2026-11-18

## The case

A transactions model, found in an audited dbt project and restated here with
generic names. Rows from account and card transactions are joined to lookup
tables, combined with `UNION ALL BY NAME` (tagged by `is_card`), and then
labelled. The assertion is UNKNOWN, as it should be, for three reasons:

1. **A join that multiplies rows.** `account_rows` joins `accounts` on
   `account_id` alone. `accounts` is unique only on `(account_id,
   organisation_id, user_id)`, so an account shared by two users matches
   twice. The duplicates are real: with `user_id` taken from `a`, each
   transaction copy comes out once per user of the account.
2. **A key the tables do not declare.** Even joined on `(account_id,
   user_id)` with `t.user_id` selected, `accounts` needs `UNIQUE
   (account_id, user_id)`.
3. **A sqlassert gap.** The join to `(SELECT DISTINCT tax_id ...) AS f` is
   not proved many-to-one: its left operand is `lpad(regexp_replace(...))`
   (`expression-key`, see #73 item 32). With `t.counterparty = f.tax_id`
   it is.

Since 24465fc (function result types), cause 3 is gone: `lpad` and
`regexp_replace` have a result type, so the join to `f` is proved
many-to-one, and fixing 1 and 2 proves the assertion.

Fixing 1 and 2 still leaves the assertion UNKNOWN; fixing all three proves
it. Run it with:

```bash
sqlassert check --dialect duckdb --explain repro.sql
```

```sql
CREATE TABLE account_transactions (
    transaction_id VARCHAR, account_id VARCHAR, user_id VARCHAR NOT NULL,
    description VARCHAR, amount DECIMAL(18, 2), counterparty VARCHAR,
    UNIQUE (transaction_id, account_id, user_id)
);
CREATE TABLE accounts (
    account_id VARCHAR, organisation_id VARCHAR, user_id VARCHAR NOT NULL,
    UNIQUE (account_id, organisation_id, user_id)
);
CREATE TABLE card_transactions (
    transaction_id VARCHAR, card_account_id VARCHAR, user_id VARCHAR,
    description VARCHAR, amount DECIMAL(18, 2),
    UNIQUE (transaction_id, card_account_id, user_id)
);
CREATE TABLE cards (
    card_account_id VARCHAR, user_id VARCHAR NOT NULL, organisation_id VARCHAR,
    UNIQUE (card_account_id, user_id)
);
CREATE TABLE banks (organisation_id VARCHAR NOT NULL UNIQUE, bank_name VARCHAR NOT NULL);
CREATE TABLE flagged_counterparties (tax_id VARCHAR);
CREATE TABLE transaction_category (
    transaction_id VARCHAR, account_id VARCHAR, is_card BOOLEAN, category_id VARCHAR,
    UNIQUE (transaction_id, account_id, is_card)
);
CREATE TABLE users (user_id VARCHAR PRIMARY KEY, user_type VARCHAR);
CREATE TABLE users_in_scope (user_id VARCHAR PRIMARY KEY);

WITH account_rows AS (
    SELECT
        t.transaction_id, t.account_id, a.user_id, t.description, t.amount,
        FALSE AS is_card, b.bank_name, f.tax_id AS flagged_tax_id
    FROM account_transactions AS t
    LEFT JOIN accounts AS a USING (account_id)
    LEFT JOIN banks AS b USING (organisation_id)
    LEFT JOIN (SELECT DISTINCT tax_id FROM flagged_counterparties) AS f
        ON lpad(regexp_replace(t.counterparty, '[^0-9]', '', 'g'), 14, '0') = f.tax_id
    WHERE t.user_id IN (SELECT user_id FROM users_in_scope)
),
card_rows AS (
    SELECT
        t.transaction_id, t.card_account_id AS account_id, t.user_id, t.description, t.amount,
        TRUE AS is_card, b.bank_name, NULL::VARCHAR AS flagged_tax_id
    FROM card_transactions AS t
    LEFT JOIN cards AS c USING (card_account_id, user_id)
    LEFT JOIN banks AS b USING (organisation_id)
    WHERE t.user_id IN (SELECT user_id FROM users_in_scope)
),
all_rows AS (
    SELECT * FROM account_rows
    UNION ALL BY NAME
    SELECT * FROM card_rows
),
labelled AS (
    SELECT t.*, tc.category_id, coalesce(u.user_type, '?') AS user_type
    FROM all_rows AS t
    LEFT JOIN transaction_category AS tc USING (transaction_id, account_id, is_card)
    LEFT JOIN users AS u ON t.user_id = u.user_id
)
SELECT transaction_id, account_id, is_card, user_id, description, amount, bank_name, category_id, user_type
FROM labelled
/**ASSERT UNIQUE(transaction_id, account_id, is_card, user_id)**/;
```

Output (sqlassert at 56bfd35):

```text
repro.sql:61:1: error unproved-unique: /**ASSERT UNIQUE(transaction_id, account_id, is_card, user_id)**/ is not proved (UNKNOWN)
    #1 UNKNOWN: unique_set
      #2 UNKNOWN: Any alternative suffices
        #3 UNKNOWN: All premises required
          #4 PROVED: A joined row is one row of each input — LEFT JOIN users AS u ON t.user_id = u.user_id
          #5 UNKNOWN: Unique-set columns are not covered
        #6 UNKNOWN: All premises required
          #7 PROVED: many_to_one_join — LEFT JOIN users AS u ON t.user_id = u.user_id
            #8 PROVED: All premises required
              #9 PROVED: Right columns bound for each left row — LEFT JOIN users AS u ON t.user_id = u.user_id
                #10 PROVED: Equality fixes the matched column for each row of the other input — t.user_id = u.user_id (line 57); users AS u; t.user_id
              #11 PROVED: The columns determine the row — users AS u
                #12 PROVED: Determined in the input — users AS u
                  #13 PROVED: Functional dependency — CREATE TABLE users (user_id TEXT PRIMARY KEY, user_type TEXT)
                    #14 PROVED: Any alternative suffices
                      #15 PROVED: Accepted UniqueSet — CREATE TABLE users (user_id TEXT PRIMARY KEY, user_type TEXT)
                    #16 PROVED: In the requested set — CREATE TABLE users (user_id TEXT PRIMARY KEY, user_type TEXT)
          #17 UNKNOWN: Unique-set columns are not covered
        #18 UNKNOWN: All premises required
          #19 PROVED: A joined row is one row of each input — LEFT JOIN transaction_category AS tc USING (transaction_id, account_id, is_card)
          #20 UNKNOWN: Unique-set columns are not covered
        #21 UNKNOWN: All premises required
          #22 PROVED: many_to_one_join — LEFT JOIN transaction_category AS tc USING (transaction_id, account_id, is_card)
            #23 PROVED: All premises required
              #24 PROVED: Right columns bound for each left row — LEFT JOIN transaction_category AS tc USING (transaction_id, account_id, is_card)
                #25 PROVED: Equality fixes the matched column for each row of the other input — transaction_id (line 56); transaction_category AS tc
                #26 PROVED: Equality fixes the matched column for each row of the other input — account_id (line 56); transaction_category AS tc
                #27 PROVED: Equality fixes the matched column for each row of the other input — is_card (line 56); transaction_category AS tc
              #28 PROVED: The columns determine the row — transaction_category AS tc
                #29 PROVED: Determined in the input — transaction_category AS tc
                  #30 PROVED: Functional dependency — CREATE TABLE transaction_category (transaction_id TEXT, account_id TEXT, is_card BOOLEAN, category_id TEXT, UNIQUE (transaction_id, account_id, is_card))
                    #31 PROVED: Any alternative suffices
                      #32 PROVED: Accepted UniqueSet — CREATE TABLE transaction_category (transaction_id TEXT, account_id TEXT, is_card BOOLEAN, category_id TEXT, UNIQUE (transaction_id, account_id, is_card))
                    #33 PROVED: In the requested set — CREATE TABLE transaction_category (transaction_id TEXT, account_id TEXT, is_card BOOLEAN, category_id TEXT, UNIQUE (transaction_id, account_id, is_card))
                    #34 PROVED: In the requested set — CREATE TABLE transaction_category (transaction_id TEXT, account_id TEXT, is_card BOOLEAN, category_id TEXT, UNIQUE (transaction_id, account_id, is_card))
                    #35 PROVED: In the requested set — CREATE TABLE transaction_category (transaction_id TEXT, account_id TEXT, is_card BOOLEAN, category_id TEXT, UNIQUE (transaction_id, account_id, is_card))
          #36 UNKNOWN: Unique-set columns are not covered
1 file checked: 1 assertion (0 PROVED, 1 UNKNOWN), 1 error, 0 warnings
```

None of the three causes appears. Every UNKNOWN leaf is "Unique-set columns
are not covered" at the outermost joins, whose own many-to-one proofs fill
most of the output. Nothing descends into `all_rows` or its inputs.

## What a useful explanation says

For this case, something like:

```text
UNIQUE(transaction_id, account_id, is_card, user_id) on the final SELECT is UNKNOWN:
  labelled keeps the Unique Sets of all_rows (both joins are many-to-one)
  all_rows: UNION ALL BY NAME, inputs separated by is_card; each input must be unique
    account_rows is not unique on (transaction_id, account_id, user_id):
      line 33  LEFT JOIN accounts AS a USING (account_id): not many-to-one,
               accounts has no Unique Set within (account_id)  [no-unique-set (partial-key)]
      line 35  LEFT JOIN (SELECT DISTINCT tax_id ...) AS f: not many-to-one,
               its key is compared with an expression  [expression-key]
    card_rows: unique on (transaction_id, account_id, user_id)  PROVED
```

## To do

- [x] Follow an uncovered Unique Set into the input that lacks it, through
  projections, filters and CTE boundaries, to the first relation that loses
  it, and name that relation by its CTE or view name and line.
- [x] Where a join loses it, give the join's own Unproved Join Reason (the
  same reason and detail the join cardinality report uses) instead of a
  generic "not covered".
- [x] For a set operation, say whether its inputs are separated and which
  input is not unique.
- [x] Hide the PROVED subtrees of an UNKNOWN proof by default (one line each,
  with a flag to expand), and name the alternatives tried in plain words
  instead of "Any alternative suffices" / "All premises required".
- [x] Print each relation once by name, not its whole `CREATE TABLE` on
  every line that cites it.
- [x] For `untyped-key`, name where the type is lost: the column, its
  expression, the relation and line (`_type_loss` walks down to it, then
  keeps only the label). Seen on a real project: 23 joins said `computed`,
  and all came down to two causes: `x::varchar` on the key columns (a cast
  to text has no type, `_cast_typing`) and calls lowered without a result
  type (`lpad`, `regexp_replace`, `date_trunc`, and a CASE over them).
  Finding that took a monkeypatched analysis; the explanation should say
  it.
- [x] When a premise needs a column's type and it is unknown, say why, from
  the reason `scalar_typing` already returns. (The example once given, a
  cast of text keeping the operand's collation, no longer applies: a CAST
  to text has the type it names.)
- [x] Warn `unknown-function` (a Diagnostic) when a call lowers with no
  result type the dialect fixes, naming the function, so a gap in
  `_result_type` shows where it is written instead of as an unknown type
  further down.
- [x] The dbt audit report gives, for each unproved join, the cause the
  explanation names, grouped by cause, so one pattern behind many joins
  shows at a glance.
- [x] Keep this case as a test: the explanation names lines 33 and 35, and
  after fixing them, the next cause.

## Done

`rules/causes.py` walks from the asserted relation to the Causes
(CONTEXT.md, Cause): through Aliases, projections, filters, semi joins and
CTE or view boundaries; a join that is many-to-one (one-to-many) is one
PROVED line and the walk follows its left (right) input, any other join is
a Cause with its Unproved Join Reason and the key gap of the input it
matches; a UNION says which column separates its inputs and walks each; a
table, GROUP BY or DISTINCT whose keys the columns miss is a Cause with
its closest minimal keys (ties all shown) and what each lacks; for a
PRIMARY KEY, a column that may be NULL is a Cause naming the join that pads
it. Each Cause is tagged `[sql]`, `[declare]` or `[sqlassert]`.

`check` prints the Causes under the finding always, at `path:line:column`
(joins, FROM items and CTE names now carry their span); `--explain` prints
the walk; `json` has `causes`, `sarif` `relatedLocations`, `github` a
`::notice` per Cause. Other markers keep the proof tree, a PROVED premise
one line under an UNKNOWN result (a PROVED result shows its whole proof),
`One of these suffices` / `Each of these is needed`, a `CREATE` cited by its
first words. No flag expands the folded tree: `Result.explain` on the
premise does, from Python. Tests: `tests/test_causes.py`.

Output now:

```text
repro.sql:61:1: error unproved-unique: /**ASSERT UNIQUE(transaction_id, account_id, is_card, user_id)**/ is not proved (UNKNOWN)
    repro.sql:32:10: account_transactions AS t: (transaction_id, account_id) is not a key  [sql] missing-key-columns
        closest minimal key (transaction_id, account_id, user_id), missing user_id
    repro.sql:33:5: LEFT JOIN accounts AS a USING (account_id) is not many-to-one  [sql] no-unique-set (partial-key)
        accounts AS a: (account_id, user_id) is not a key
        closest minimal key (account_id, organisation_id, user_id), missing organisation_id
```

The first Cause is one the issue's list missed: with `a.user_id`
selected, `t`'s key `(transaction_id, account_id, user_id)` is not
covered either, whatever the join.

Found on the way: `JOIN b ON lower(b.code) = a.code` is classified
`no-unique-set (undeclared-key)`, a reason about the left input (`a.code`
has no key), so the Cause reads `[declare]` while what loses the right
input's key is the expression. `unproved_join` reports one reason for both
directions; a join Cause should take the reason for the direction the walk
needs (many-to-one).

Left open: the type-loss items above, `unknown-function`, and the dbt audit
grouping, which can now group on a Cause's `code`.

## Plan: Causes for every marker

A survey at a32d000: one UNKNOWN case per marker kind, and 22 edge cases of
the Unique Set walk. Each marker other than UNIQUE and PRIMARY KEY still
prints its proof tree; most of those trees repeat one reason down a chain
of relations and never say where to act.

| Marker | Explanation today | What it lacks |
|---|---|---|
| `UNIQUE`, `PRIMARY KEY` | Causes (a32d000) | the walk bugs in phase 1 |
| `MANY TO ONE`, `ONE TO MANY`, `UNIQUE` (join), `ONE TO ONE` | "No known unique set on this relation — x" | descends nowhere: `x` is a CTE over `emails`, which has no key |
| `EXACTLY ONE` | 17 lines, three premises | at most one, at least one, non-null left columns: each needs its own walk |
| `NOT NULL` | "'name' is padded by the LEFT JOIN" | no location or tag; a nullable table column is not traced to where it is read |
| `NOT NULL ELEMENTS` | a chain of `_column_elements` lines | the one fact (`tags` is nullable in `events`) at the end |
| `FOREIGN KEY` | 29 lines, `referential_coverage` repeated per relation | where coverage is lost: the table with no Foreign Key, or the relation that breaks it |
| `ENUM`, `EXHAUSTIVE` | 27 VALUE lines of "No finite domain is known" | the column with no domain, or the source that admits the value no arm lists |
| `DETERMINES` | "'email' is not determined — x" | descends nowhere: the join to `emails` is not many-to-one |

### Phase 1: fix the Unique Set walk

1. **Join direction.** Today a join that is one-to-many is a PROVED line,
   and the walk goes on into the input whose key is missing
   (`users u LEFT JOIN emails e`, `PRIMARY KEY(id)` blames
   `emails AS e` and calls the join "one-to-many"). The cardinality a join
   needs depends on which input the asserted columns come from. If they
   fix one input's rows, the join must match each of those rows at most
   once; if they fix neither, follow the input the join's cardinality
   keeps. A join that falls short is the Cause, with the other input's key
   gap as its detail. Seen in `FROM emails JOIN users`, `RIGHT JOIN`, a
   derived table, and a scalar subquery beside a join.
2. **`unproved_join(join, direction)`.** It gives one reason for both
   directions: `JOIN b ON lower(b.code) = a.code` reports
   `no-unique-set (undeclared-key)`, a fact about `a`, while what loses
   `b`'s key is the expression. Take the reason for the direction the walk
   needs; the join cardinality report and the dbt audit get the same fix.
3. **Locations for the rest.** Set operations, GROUP BY, DISTINCT (ON) and
   QUALIFY have no span, so their Causes read "the final SELECT" with no
   line. Record the clause span (the parser keeps offsets in `_SPAN`
   already) and name the clause: "GROUP BY user_id, ts".
4. **Internal names leak.** A GROUP BY or PARTITION BY on a column not
   selected shows as ` grouping2`, ` partition2`. Name the expression
   (`ts`).
5. **EXCEPT ALL, INTERSECT ALL.** "It has no Unique Set: declare one" on a
   set operation is wrong. EXCEPT keeps the left input's rows: follow it.
   INTERSECT ALL keeps either input's: follow both.
6. **A computed asserted column.** `lower(email) AS e`: the Cause is the
   projection, "`e` = LOWER(email) may give two rows one value" [sql], not
   "users: none of its columns is fixed". A window column is [sqlassert]
   at the select item.
7. **Unsupported inputs.** UNNEST shows "subquery t: its rows are not
   modelled" with no location or construct; give both (the construct is
   in `program.unsupported`).
8. **A table with no CREATE.** Say so ("ghosts has no CREATE TABLE: its
   keys are unknown") and point at the `undeclared-table` warning, rather
   than "declare a Unique Set".
9. **"declare one if it holds"** only for a table or view; a derived
   relation gets its own reason.
10. **Union inputs that are not CTEs** read "the first input": name them by
    their SELECT's location.

### Phase 2: join cardinality assertions

`MANY TO ONE` asks whether the bound columns of the right input are a
Unique Set of it: the Phase 1 walk, started at the right input. Headline
Cause: the join with its direction's Unproved Join Reason; then the walk
into the input (`x` → `emails: (user_id) is not a key` [declare]). `ONE TO
MANY` mirrors it; `UNIQUE` and `ONE TO ONE` give both directions' Causes.
`EXACTLY ONE` lists its three premises, each with its own Causes: at most
one match (this walk), at least one (Phase 4), non-null left columns
(Phase 3).

### Phase 3: NOT NULL (and the nullable part of PRIMARY KEY, EXACTLY ONE)

A walk over `_null_sources`. A padding is a Cause [sql] at the join's span:
"LEFT JOIN orgs AS o pads `name`" (a WHERE or ON condition that rejects
NULL removes it). An organic source from a table is a Cause [declare] at
the FROM item that reads it: "`org_id` is nullable in users". One from an
expression is [sql] at the select item (NULLIF, CASE without ELSE), or
[sqlassert] when the expression is not modelled. A set operation is walked
per input. `NOT NULL ELEMENTS` is the same over `_column_elements`.

### Phase 4: FOREIGN KEY, and EXACTLY ONE's "at least one"

Follow the referencing columns down through the relations that keep each
row's values (projections, filters, joins that do not change them) to the
table with no Foreign Key: a Cause [declare] at the FROM item, "users.org_id
has no Foreign Key to orgs(id)". A relation that breaks coverage on the way
(a computed column, an opaque input, a set operation input that lacks it)
is a Cause of its own. The referenced side: a set that is not a Unique Set
gets the Phase 1 walk; a filter on the referenced table that drops rows is
[sql].

### Phase 5: ENUM and EXHAUSTIVE

Follow the column through `_domain` to where it stops being enumerated or
admits a value the marker does not list. A source column with no domain is
a Cause [declare] at the FROM item ("users.status is not enumerated: a CHECK
(status IN ...) or DECLARE ENUM states it"). An expression whose values are
not enumerated is [sql] or [sqlassert] at the select item. A value that
escapes is a Cause at the source that admits it: "'refunded' comes from the
DECLARE ENUM on line 4", from `_domain`'s members, union inputs and
COALESCE or CASE arms.

### Phase 6: DETERMINES

The Phase 1 walk with the dependent column as the target in place of the
Row Identity: "`email` is not determined: LEFT JOIN emails AS e is not
many-to-one". It is one closure question, like a Unique Set.

### Phase 7: what still prints a proof tree

Fold an analysis's own line (`non_null_column — name`, `_domain — x`) into
the premise it wraps, and a chain of VALUE lines with one reason into one
line. This is for whatever has no walk yet, and for `suggest --explain`.

### Phase 8: consumers

- `sqlassert-dbt`: its unproved-marker and unproved-test reports print
  `evidence.explain()` (`program.py`); print the Causes.
- The dbt audit groups unproved joins by Cause code (the to-do above).
- The type-loss items become Cause details: `untyped-key (computed)` names
  the expression that has no type, and the column and line where it is
  computed.

### Shared shape and tests

- One Cause shape (`reporting.Step`) for every marker; `rules/causes.py`
  becomes a package with one walk per question (unique, null, coverage,
  domain), on shared helpers (places, spans, key gaps).
- A walk only reads the analyses the proof ran, so outcomes cannot change.
  A test over every `.sqltest` case asserts it: each UNKNOWN marker of a
  kind with a walk has at least one Cause, and no PROVED marker has one. The
  count without a Cause is the coverage still missing.
- Per phase, cases in `tests/test_causes.py`, including each edge case
  above.

Order: 1 (with 2), then 2, 3, 6, 4, 5, 7, 8. Phase 1 fixes what already
ships. Phases 2, 3 and 6 reuse its machinery. Phases 4 and 5 need walks of
their own.

## Plan done

All eight phases, on branch `causes-everywhere`:

- Phase 1: joins are direction-aware (`unproved_join(join, matched)`); a
  many-to-one join sends the walk into its left input; GROUP BY, DISTINCT,
  QUALIFY, set operations, selects, table functions, WHERE and CASE carry
  their span; hidden keys show as their expression; EXCEPT ALL and INTERSECT
  ALL follow their left input; a computed or window column is a Cause at the
  select; UNNEST repeats its left rows; a table with no CREATE says so.
- Phase 2: MANY TO ONE, ONE TO MANY, UNIQUE, ONE TO ONE start the walk at the
  matched input; EXACTLY ONE lists its three halves.
- Phase 3: NOT NULL and NOT NULL ELEMENTS read the Null Source evidence to its
  leaves.
- Phase 4: FOREIGN KEY reads the coverage evidence to its leaves; the
  referenced side gets the Unique Set walk.
- Phase 5: ENUM and EXHAUSTIVE name the column with no domain, or the values
  not listed and where each comes from.
- Phase 6: DETERMINES is the walk with the dependent column as its target.
- Phase 7: the proof tree folds an analysis's line into its result.
- Phase 8: dbt explanations lead with Causes on model lines; an untyped key
  names where its type is lost; the audit groups untyped keys by shape.

The `.sqltest` harness now fails an UNKNOWN assertion with no Cause, or a
PROVED one with any: all 858 UNKNOWN assertions in the corpus have one.

The last two items, done after the merge:

- An untyped key says why its type is unknown. `scalar_typing` keeps the
  unknown premises in its evidence, and `untyped_source` follows them to the
  deepest expression with no known type: a call with no result type, a
  function sqlassert does not model, or a literal with no type claimed,
  named when it is nested in the key (`CONCAT(doc, 'a') has no result type
  sqlassert knows`, inside a CASE).
- `unknown-function` warns, where the call is written, of a function call
  whose result type sqlassert does not know for the dialect (neither fixed
  nor following an argument's). It is a SQL warning: `analyze_database`
  keeps it. Operators, CASE, NULLIF, COALESCE, CAST, aggregates and windows
  are typed by their operands, or not by the call, and never warn.

Left as it is: a set operation's location is its first input's first token,
not the operator.
