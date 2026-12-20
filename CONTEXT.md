# SQL Assertion Analysis

This context describes static claims about SQL queries and the evidence used to establish them without inspecting table data.

## Language

**Assertion**:
A request from a SQL author to validate that a Property holds, like an
assertion in a programming language. An Assertion is a proof obligation: it
does not make the Property true, and remains Unknown when no proof is available.
_Avoid_: Property Declaration, assumption, annotation

**Property Declaration**:
A trusted statement from a SQL author that a Property is true. A Property
Declaration places that Property directly among the program's declarations,
contributes Knowledge without requiring proof, and does not produce an
assertion result.
_Avoid_: Assertion, Proof, Create Statement

**Join Cardinality**:
Which inputs' rows a join can repeat, read in FROM order (the left input is
everything before the join, the right its joined source). A row of one input
appears once per matching row of the other, or once padded.
- **Many To One Join**: no left row is repeated: each matches at most one right row.
- **One To Many Join**: no right row is repeated. A table function or UNNEST
  in FROM whose argument reads the left input is one: it is evaluated once per
  left row, so each of its rows belongs to one left row (it repeats left rows,
  never right ones). One that does not read it is a cross join of unknown rows.
- **One To One Join**: neither.
- **Unique Join** (`UNIQUE`, `NOT MANY TO MANY`): rows of at most one input
  are repeated; the join is not many to many.
A SEMI or ANTI join has no Join Cardinality: it outputs no right rows.
_Avoid_: Unique join marker, duplicate check, 1:N

**Unproved Join Reason**:
Why a join has no proved Join Cardinality, the first that applies:
`unsupported` (an input sqlassert does not model: LATERAL, or a table function
or UNNEST whose columns are not known; or the join sits in an opaque SELECT),
`unconstrained` (no ON equality between the inputs or to a
constant: a cross or range join), `unresolved-key`, `untyped-key` (with
where the type is lost: `values`, `computed`, `opaque-relation`,
`set-operation`, `table`, `type-mismatch`), `expression-key` (every equality
compares an expression that binds no column: a deterministic function of one
input's columns binds the other's column when the comparison fixes it, and
a one-to-one function of a column (`-x`, `x + 1`, `x * 2` over exact numbers,
a cast the dialect's cast table keeps one-to-one: `CAST(n AS VARCHAR)`) binds
that column; a product of columns, a remainder, a float, a lossy cast
(`CAST(s AS INT)`), a volatile function does not),
`no-unique-set` (the bound columns reach the Row Identity of neither input),
with who can act, the first that applies: `cascade` (an input has a join with
no proved Join Cardinality or an unsupported construct below it, so fixing that
may fix this one), `partial-key` (the equalities bind part of a known Unique
Set and the rest of ON is a range or inequality: the join is as constrained as
written), `undeclared-key` (no known Unique Set covers the bound columns: one
the project could declare). A diagnostic about a missing proof, never a claim
about the data: an `unconstrained` join is not shown to be many to many.
_Avoid_: Many-to-many join (for `unconstrained`), failure reason

**Cause**:
Where an UNKNOWN assertion's Property is lost, found by following its columns
from the asserted relation through the relations they pass through
(`rules/causes`, one walk per question). For a Unique Set, a Functional
Dependency or a Join Cardinality: a join that is not many-to-one in the
direction needed (with its Unproved Join Reason), a UNION no asserted column
separates, a computed column, or a relation whose keys the columns miss (with
its closest minimal keys and what each lacks). For non-null columns: a Null
Source. For Referential Coverage: the table with no Foreign Key, or the
relation that breaks it. For an Enumerated Domain: the column with no domain,
or the source that admits a value not listed. Tagged with who can act: `sql`
(the query as written loses it), `declare` (a key, NOT NULL, Foreign Key or
domain the tables do not declare), `sqlassert` (a construct or comparison
sqlassert does not see through). Read from the analyses the proof ran: never
a Disproof, and it never changes an outcome. Every UNKNOWN assertion has one.
_Avoid_: Blame, root cause, error

**Inflated Aggregate**, **Possibly Inflated Aggregate**:
An aggregate whose argument's rows a join may repeat (a Hazard). A Possibly
Inflated Aggregate is through a join that is not proved to be a Unique Join
(which input repeats is not known); an Inflated Aggregate through a One To
Many (or Many To One) Join whose argument is on the side with one row per key
(that side is known to repeat, once per match). One join is enough for
either.
_Avoid_: Fan trap, chasm trap (the textbook traps need two joins: a chain or
a fork of one-to-many joins)

**Exact Comparison**:
An equality `left = right` that is equal: a TRUE comparison means both sides
are the same value. Both operands have a known type and each widens,
unchanged, into the type the engine compares in
([ADR 0007](docs/adr/0007-exact-comparisons-assume-values-in-range.md) lists
which). An unknown type is none. What an equality merges into an Equality
Group, and the domains and foreign-key coverage it moves, ask this
([ADR 0009](docs/adr/0009-equal-and-fixing-comparisons.md)).
_Avoid_: Same type, lossless comparison

**Fixing Comparison**:
An equality `a = b` that fixes `a`: once `b`'s value is known, at most one
value of `a` makes it TRUE. An Exact Comparison is one; so is one where the
engine casts a side into the other's type keeping different values
different (the dialect's cast table, `DialectSemantics.casts`), both compared
by identity (a DATE beside a TIMESTAMP is its midnight: each fixes the other,
though they are not the same value). What an
equality binds as a join key, pins, or makes a Functional Dependency of, ask
this ([ADR 0009](docs/adr/0009-equal-and-fixing-comparisons.md)).
_Avoid_: Determining comparison

**Cast Table**:
A dialect's facts about casts between type families (`DialectSemantics.casts`,
[ADR 0011](docs/adr/0011-builtin-properties-are-functions-of-their-arguments.md)):
each cast keeps every value (widening), changes values but keeps different
ones different (injective: an integer as text, a DATE as its midnight), or
may make two values one (lossy: text read as a number, a float, narrowing).
An explicit `CAST` keeps keys and binds join keys when it is not lossy; a
comparison asks it for the side the engine casts.
_Avoid_: Injective casts, implicit cast list

**Lossy Comparison**:
An equality comparison (`=`, `<>`, `IS [NOT] DISTINCT FROM`, an IN list or
subquery) whose operands both have a known type and that is not an Exact
Comparison because a float is on either side or because text is compared with
another type (a Hazard;
[ADR 0007](docs/adr/0007-exact-comparisons-assume-values-in-range.md) owns
the cases). An ordering (`<`, `>`) is none, and so is an operand whose type
is unknown.
_Avoid_: Float equality, implicit cast, float comparison (an ordering is fine),
precision loss, rounding comparison

**Exactly One Join Assertion**:
An assertion that every row of a join's left-hand input matches exactly one
right-hand row, so the join neither multiplies nor removes left rows and a left
join null-extends none of them. It combines a Many To One Join (at most one match)
with guaranteed matching (at least one): an ON made only of equalities (`=`,
or `IS NOT DISTINCT FROM`, which is `=` once the left columns are non-null)
between left and right columns, non-null left columns, and Referential Coverage of the
left columns, as one tuple, onto the right columns they are paired with.
_Avoid_: Lookup join, mandatory join, 1:1 join

**Exhaustive Case Assertion**:
An assertion that a simple `CASE` has an explicit `WHEN` arm for every value
of its operand's Enumerated Domain, so no non-null operand value reaches
`ELSE`. `ELSE` never counts as an arm; a NULL operand is left to `NOT NULL`.
_Avoid_: Complete case, total match

**Unique Set Assertion**:
An assertion that a named set of a Select Expression's output columns forms a Unique Set, or, when asserted as a key, a Candidate Key.
_Avoid_: Unique constraint, primary key marker, uniqueness check

**Property Marker**:
The comment syntax an author writes to introduce an Assertion or Property
Declaration. An Assertion Marker means “please validate that this is true”; a
Property Declaration Marker means “I state that this is true.” The marker is
syntax, while the Assertion or Property Declaration determines how its Property
enters reasoning. A comment shaped like a marker but not recognized as one is
reported rather than ignored, because a marker its author believed in is worse
than no marker at all.
_Avoid_: Assertion, Property Declaration, annotation, hint

**Property**:
A structural semantic statement about a relation or query construct. A
**Public Property** is user-facing: an Assertion wraps one as a query, while a
Property Declaration lists one as accepted Knowledge (Join Cardinality, Unique
Set). A **Private Property** is one the analysis derives only to prove others,
and the user never names (Exact Comparison). An Analysis Function evaluates
either kind.
_Avoid_: Rule, flag, internal fact

**Analysis Function**:
The implementation that evaluates a Property, Public or Private, or derives
another value, over the semantic program, returning an Analysis Result.
_Avoid_: Rule, property

**Analysis Result**:
The value computed by one Analysis Function together with the evidence for that
value. Its evidence is represented directly by its reason, subjects, premises,
and members rather than by a separate evidence object.
_Avoid_: Proof, property

**Result Value**:
The computed value inside an Analysis Result: whether a Public or Private
Property holds, or another derived value.
_Avoid_: Property, proof

**Evidence**:
The reasons and prior Analysis Results that justify an Analysis Result's value.
A Proof is Evidence for a Boolean Result Value that is true.
_Avoid_: Result Value, assertion

**Proof**:
A true Boolean Analysis Result whose Evidence establishes that a Property
follows from known facts and inference rules.
_Avoid_: Successful check, guess

**Unknown**:
An outcome meaning that available knowledge is insufficient to prove or disprove an assertion.
_Avoid_: Invalid, false

**Disproof**:
Evidence establishing that an assertion is false, rather than merely lacking a proof.
_Avoid_: Unknown, validation failure

**Diagnostic**:
An explicit report that part of a SQL program could not be analyzed, such as an unsupported statement, a duplicate declaration, or an assertion the analysis never reached. A diagnostic describes a limit of the analysis rather than a property of the query, and is never a Disproof.
_Avoid_: Error, warning, validation failure, unknown

**Connection Warning**:
A Diagnostic reported apart, in `Report.warnings`, when the SQL alone lacks a fact a database connection would supply: a table with no `CREATE`, or an unqualified column more than one undeclared source may own. The affected facts are unknown; the warning names the fix. It never fails a Report, and `analyze_database` emits none ([ADR 0005](docs/adr/0005-analyze-sql-without-a-connection.md)). `Report.warnings` also carries the other facts the SQL leaves open: a CHECK constraint whose shape states no Enumerated Domain (`ignored-check-constraint`), a comparison of a `CAST` of a timestamp that keeps its zone (`zoned-timestamp-cast`: Trino's), a comparison of a composite column or `CAST` whose elements may be NULL (`composite-comparison`), a name that may be one the engine gave a repeated column of a derived table (`ambiguous-duplicate-column`: DuckDB names the repeats of `k` `k_1`, `k_2`, ..., so `s.k_1` is not a real `k_1` and binds nothing), a proved Property that holds trivially because a column it names is always NULL (`always-null-column`, once per column: an empty Enumerated Domain satisfies every ENUM and EXHAUSTIVE, and NULL exempts a row from a Unique Set, a dependency's determinant, Referential Coverage and Non-Null Elements), and a function call whose result type sqlassert does not know for the dialect (`unknown-function`, where it is written: its value has no known type, so an equality on it binds nothing; a `CAST` to the type it returns fixes it). All six are about the SQL itself, so `analyze_database` keeps them; an ignored CHECK there may be one a catalog table declares.

**Non-Null Elements**:
A Property of composite columns (ARRAY, ROW, MAP): no element of a listed
column's value is NULL, nested ones included (`NOT NULL ELEMENTS`). The value
itself may be NULL. No catalog states it; a comparison of composites is
non-null only when it holds for each composite operand.
_Avoid_: Non-null array, element constraint

**Grouping Key**:
A scalar expression whose value identifies a group produced by aggregation. The complete set of grouping keys uniquely identifies rows produced by an ordinary aggregation.
_Avoid_: Aggregate predicate

**Aggregate Expression**:
An expression that computes one value from the rows in a group, such as `sum(amount)`.
_Avoid_: Aggregate predicate, grouping key

**QualifyByPartition**:
A relational operation that retains rows according to a window-derived position within each partition. It establishes uniqueness only when its condition guarantees at most one retained row per partition.
_Avoid_: Deduplicate

**Relation Expression**:
A semantic operation that produces a relation with its own output columns.
**Relation Operation** is a synonym used when focusing specifically on the
topmost operation of the expression.
_Avoid_: Relation definition, relation instance, plan

**Named Relation**:
The reusable meaning declared by a table, view, or CTE, shared by every reference to that declaration.
_Avoid_: Relation definition, alias

**Alias**:
One occurrence of a relation expression in a query scope, including an occurrence whose name is implicit.
_Avoid_: Relation instance, named relation

**Output Column**:
One named value produced by one relation expression. A pass-through operation produces a fresh Output Column referring to the upstream one.
_Avoid_: Column instance

**Column Reference**:
A scalar expression that reads an upstream Output Column.
_Avoid_: Input column, column identifier

**Origin**:
The SQL location or catalog object from which a semantic element or piece of knowledge arose.
_Avoid_: SQLGlot node

**Finding**:
What `sqlassert check` reports for one SQL Program: an `UNKNOWN` assertion
(coded `unproved-` and its marker, e.g. `unproved-unique`) or a Diagnostic (error level, failing the check), or a Connection Warning (warning
level, never failing it). A Finding is located at its Origin's span, when it
has one: the Property Marker as written.
_Avoid_: Violation, failure, lint

**Knowledge**:
Properties accepted as true for inference. Knowledge may come from a catalog,
an explicit Property Declaration, query structure, or a proved Assertion. A
Property Declaration is therefore a source of Knowledge; an Assertion is a
query whose Property is not accepted as Knowledge unless proved. Knowledge is
the status and collection of accepted Properties, not a separate Property base
type. It contains no SQL definitions or parser structures.
_Avoid_: View SQL, database connection, SQLGlot AST

**Unique Set**:
A set of relation columns whose fully non-null value combinations cannot repeat. Rows containing null in the set are not guaranteed to be distinct from one another.
_Avoid_: Candidate key

**Derived Unique Set**:
A Unique Set established for one Relation Expression by functional dependencies rather than stated directly: its columns determine the relation's Row Identity, possibly through Unique Sets and dependencies of upstream Relation Expressions.
_Avoid_: Propagated key

**Non-Null Unique Set**:
A Unique Set whose columns are all non-null, so every row has a distinct, complete value combination. In theory terms a non-null superkey: it need not be minimal. The marker alias `KEY` names it for brevity.
_Avoid_: Candidate key, primary key, nullable unique set

**Referential Coverage**:
A Property between ordered referencing columns of one relation and equally
many ordered referenced columns of another, paired by position: every row whose
referencing columns are all non-null has a referenced row equal to it on the
paired columns. A row with any null referencing component is exempt (SQL
`MATCH SIMPLE`). Knowledge -- a `REFERENCES` constraint, a catalog foreign key,
or a Foreign Key Property Declaration -- supplies Referential Coverage only.
_Avoid_: Inclusion dependency, reference check

**Foreign Key**:
Referential Coverage onto a Unique Set of the referenced Named Relation. Each
referencing row with no null component therefore matches exactly one referenced
row. The Unique Set must be proved or declared on its own; declaring a Foreign
Key never vouches for it.
_Avoid_: Reference, relationship, join key

**Functional Dependency**:
A Property of a relation, written `X → Y` (`DETERMINES`): any two rows that agree on the columns X also agree on the columns Y, for every database the schema allows. Strict when NULL counts as agreeing with NULL; lax when it holds only on rows whose X columns are all non-null.
_Avoid_: Correlation, derived column

**Enumerated Domain**:
A Property of one column: every non-null value it takes belongs to a finite set
of literals, for every database the schema allows. It says nothing about which
values occur (occurrence), and NULL is outside it, governed by `NOT NULL`
(nullability). It is a structural claim sqlassert proves or is told, not a
database enum type, though a catalog's enum type could supply it as Knowledge.
_Avoid_: Enum type, value set, check constraint

**Equality Group**:
An analysis-only set of one relation's output columns that carry the same value on every row: merged by strict equalities (`WHERE`, inner-join and semi-join `ON` `a = b`, or `a IS NOT DISTINCT FROM b`, NULL then being a shared value; a semi join's through the matched right row's columns) that are an Exact Comparison, never by an outer join's `ON`. Implicit casts and case-insensitive default collations (MySQL's) do not establish value identity; a `COLLATE` is unsupported. Stronger than a pair of Functional Dependencies, which an injective `a = f(b)` also satisfies. Value facts such as Enumerated Domains and Foreign Keys read it; uniqueness does not.
_Avoid_: Equivalence class, alias set

**Null Source**:
A reason an output column may be NULL: organically (a nullable source column, an expression whose nullability is not modelled, a NULL literal) or because an outer join padded its row. A column is non-null when it has no Null Source; a condition never TRUE on the rows a join pads (null-rejecting on a padded column, or on every part of an OR over them) proves that join matched and removes that padding from every column it padded.
_Avoid_: Nullable flag, null-extension

**Row Identity**:
An analysis-only value that tells apart every row of one Relation Expression, duplicates included. A column set is a Unique Set when it determines the relation's Row Identity. Never appears in the IR, in SQL, or to authors.
_Avoid_: rowid, ι, row number

**Select Expression**:
The `SELECT` query body common to a Root Select, a view or CTE definition, and a subquery, independent of how it is introduced into the program.
_Avoid_: Select-like expression, query, statement

**Attachment Site**:
A place in the SQL text where a Property Marker can be written: right before a
JOIN, right after the last token of a Select Expression (of the whole query,
for a set operation: its last operand ends there too, so it has none), or
right before a simple `CASE`. Every marker attaches at one; `suggest` names each site by its
line and what it marks. The Hazards of a set operation's last operand are
reported at that shared site, saying they are in the last operand of the
operator (a parenthesised last operand has a site of its own).
_Avoid_: Marker position, anchor

**Rewrite**:
A rewrite of the SQL itself, at one Attachment Site, that a Proof shows leaves
the program's result unchanged as a multiset: an outer join that cannot keep a
padded row written as an inner join, a join that is redundant or only filters,
a redundant `DISTINCT` or grouping column, an unused CTE. It guarantees the
same rows (but for the one precision case ADR 0010 accepts); a column's name,
type or precision may change, or its arithmetic overflow, which makes it a
Rewrite with Caveat.
Otherwise (same rows, same column names and types, no new error) it is a plain
Rewrite, suggestion type `rewrite`
([ADR 0010](docs/adr/0010-what-a-rewrite-preserves.md)). `suggest` ranks
Rewrites before Rewrites with Caveat, those before markers to paste, and
those before Hazards. Every
Rewrite is made by its Rewrite Edits, and is offered only with them.
_Avoid_: Improvement, optimization, lint, hint

**Rewrite Edit**:
One exact text change a Rewrite makes to the SQL it was found in: replace
the text between two source offsets with a replacement, placed from the
SQL's tokens. An edit never deletes a comment or Property Marker in the text
it replaces: it keeps them. What `suggest` shows of a Rewrite (the rewritten
SQL, its diff, the dbt diff against the compiled SQL) is derived from its
edits, and the equivalence tests run exactly the SQL they make.
_Avoid_: Patch, fix, rewritten query (for the edits themselves)

**Rewrite with Caveat**:
A Rewrite that may change an output column's name, type, precision or
overflow, its message naming the column and the risk (suggestion type
`rewrite with caveat`): a `GROUP BY` whose groups are single rows, written
as a projection, replaces `sum(x)` by `x` (DuckDB's HUGEINT sum becomes x's
INTEGER, and `sum(x) + 1` as `x + 1` may overflow) and `avg(b)` of a BIGINT
by `b` (exact, where avg's DOUBLE may round). Names, and type changes that
reach a condition, are in
[ADR 0010](docs/adr/0010-what-a-rewrite-preserves.md). A
replacement whose value differs otherwise (`sum` of a BOOLEAN counts it) or
whose type is unknown is no Rewrite.
_Avoid_: Unsafe rewrite, approximate rewrite, lossy rewrite

**Implied Condition**:
A conjunct of a WHERE or ON that the other conjuncts and the input's facts
make TRUE on every row whose columns it reads are non-null: an equality two
others chain, two sides pinned to one value, a self-join's copies of one
column, a list holding the column's whole Enumerated Domain. Its Rewrite
deletes it, or, where a column may be NULL, weakens it to `IS NOT NULL`.
Calcite's term (`RexSimplify`: terms "implied by predicates" are removed or
weakened); Paulley's subsumed predicate.
_Avoid_: Redundant condition (the literature's redundant predicates are the
ones an optimizer adds), subsumed predicate, tautology

**Hazard**:
A place whose result the SQL leaves unspecified or likely wrong, with the
failed Proof that would have pinned it: an Inflated Aggregate or Possibly
Inflated Aggregate, an unmarked
join that may be many to many, a `LIMIT`
that picks arbitrary rows among ties, a scalar subquery that may return more
than one row, an equality that is not an Exact Comparison, because it casts
text or involves a float (a Lossy Comparison), a CASE whose results have different types (the
common-type cast may lose information), a query that never returns a row,
a strange construct (a star beside GROUP BY, QUALIFY beside an aggregate with
no GROUP BY, a constant PARTITION BY key in any window: read from the syntax,
with no proof to fail), a select that outputs one name twice (a reference reads
only the first; the engine renames the others).
The SQL may be what its author meant. `suggest` lists Hazards last; the
suggestion's type (`SuggestType`) is rewrite, rewrite with caveat, marker or
hazard.
_Avoid_: Smell, code smell, lint, warning; "level" for the suggestion's type

**Create Statement**:
A top-level SQL declaration that introduces a Named Relation or related schema Knowledge into the analyzed program.
_Avoid_: Root select

**Root Select**:
The optional, single top-level select expression analyzed by a SQL program. It uses the same select-expression form as the body of a view definition but is not introduced by a create statement. A program of views alone has none: each view is analyzed as a query of its own.
_Avoid_: Main view, implicit view
