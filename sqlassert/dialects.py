"""What each SQL dialect means by the constructs the analysis depends on.

Before editing, read docs/dialects.md, "Every engine at once": a fact added
for one engine is added for every engine where the construct exists, in the
same change, tentative (from memory) where it is neither probed nor read.

One `DialectSemantics` per dialect name (SQLGlot's), read by `ir/convert/`
while it lowers SQL: which Builtins raise an error rather than return NULL,
which text compares by identity, what `||`, `concat()`, `greatest()` and
subscripts do with NULL, and which constraints the database enforces. A dialect not listed gets
`DialectSemantics()`, whose arithmetic, collation and `||` are the cautious
choice; only its keys are taken as enforced, as before dialects were listed.

Every flag is a claim about the dialect's latest release under its default
settings, strict modes on (ADR 0006): MySQL's `||` is OR, since the default
`sql_mode` has no PIPES_AS_CONCAT; Spark is modelled with ANSI mode on. `docs/dialects.md` argues each entry and says how soundness is judged
without DuckDB; `docs/dialect-provenance.json` records, per fact, the engine
versions it was certified on or the vendor doc it rests on
(`scripts/certify_dialects.py`).
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Literal

if TYPE_CHECKING:
    from sqlassert.ir.model import CastKind, CastTarget, TypeFamily

# How a dialect treats a declared key (PRIMARY KEY, UNIQUE) or foreign key:
# enforced; informational, trusted when marked `RELY`; or informational only.
type KeyTrust = Literal["enforced", "rely", "unenforced"]

# What `a || b` is: concatenation whose NULL operand makes it NULL ("strict"),
# or concatenation that may skip a NULL operand ("lenient", Postgres arrays);
# None when it is not modelled (MySQL, where it is OR).
type PipesMeaning = Literal["strict", "lenient"] | None

# What `concat(a, ...)` does with NULL: makes the result NULL ("strict"), or
# skips it, so the result is never NULL ("skips-null"); None when not modelled.
type ConcatMeaning = Literal["strict", "skips-null"] | None

# What `greatest(a, ...)` and `least(a, ...)` do with NULL: make the result
# NULL ("strict"), or skip it, so the result is NULL only when every argument
# is ("skips-null"); None when not modelled.
type GreatestMeaning = Literal["strict", "skips-null"] | None

# A modifier of a star (`DialectSemantics.star_modifiers`).
type StarModifier = Literal["except", "replace", "rename"]


@dataclass(frozen=True)
class DialectSemantics:
    # `+`, `-`, `*`, unary `-` and CAST of non-null values are never NULL: a
    # bad value raises an error. Only NULL reasoning reads it: types and
    # injectivity assume values stay in range in every dialect (ADR 0007).
    checked_arithmetic: bool = False
    # `/`, integer division and `%` by zero raise an error rather than return NULL.
    checked_division: bool = False
    # `sum` and `avg` of non-null values are never NULL: an overflow raises
    # (or widens the type) rather than returning NULL, and NaN or infinity is
    # a value, not NULL (SQLite turns NaN into NULL).
    checked_sum: bool = False
    # An implicit cast that fails raises an error, so a comparison, LIKE,
    # BETWEEN, NOT or bitwise operator of non-null operands is never NULL.
    casts_raise: bool = True
    # VARCHAR and TEXT compare by identity under the engine's shipped default
    # collation. A setting that changes that default (DuckDB's
    # `default_collation`) is out of scope, and a COLLATE is unsupported: it
    # is opaque, and a column declared with one is untyped (docs/dialects.md).
    text_is_binary: bool = False
    # A DECIMAL declared without a scale keeps each value's own scale, so
    # equal values (1.0, 1.00) may differ: neither identity nor exact.
    unscaled_decimal: bool = False
    # A TIMESTAMP WITH TIME ZONE (SQLGlot's TIMESTAMPTZ: MySQL's, BigQuery's
    # and Spark's TIMESTAMP too) holds an instant only, so equal values are
    # identical. Not where it keeps the zone it was given (Trino, Snowflake's
    # TIMESTAMP_TZ, Oracle): equal instants in two zones differ as text.
    zoned_timestamp_is_instant: bool = False
    # The casts between type families that keep different values different,
    # each `(source, target, kind)` (`ir.CastTable`, ADR 0011): "widening",
    # values unchanged, or "injective", each value changed but different ones
    # kept apart (a DATE becomes its midnight). A pair not listed is lossy.
    # Within a family the rules are general (an integer into a wider one),
    # except `("text", "sized text", "widening")`: a cast into a text type
    # shorter than the value keeps it or raises, where it does not truncate.
    # An explicit CAST asks the table, and so does a comparison of two types,
    # for the side it casts (a DATE beside a TIMESTAMP, ADR 0009). Certified
    # as `cast(T->U)=KIND`: as many distinct values after the cast as before,
    # over values chosen to break it, and a DATE equal to its midnight but not
    # to a later time that day (which an engine casting the timestamp down to
    # a DATE would match).
    casts: tuple[tuple[TypeFamily, CastTarget, CastKind], ...] = ()
    pipes: PipesMeaning = None
    concat: ConcatMeaning = None
    # What `concat_ws(sep, a, ...)` does with a NULL value (a NULL separator
    # makes it NULL either way); None where it does not exist or is not modelled.
    concat_ws: ConcatMeaning = None
    greatest: GreatestMeaning = None
    # `xs[i]` (an element of a list, array, map or struct) is NULL when `xs` is.
    subscript_strict: bool = False
    # The column order of `*` over `a JOIN b USING (k, ...)`. "standard": the
    # USING columns first in the USING list's order, then the left input's
    # others, then the right's. "left_position": each USING column stays at its
    # left input's position (DuckDB, SQLite: probed). "left_order": the USING
    # columns first, but in the left input's column order (MySQL: probed).
    # docs/dialects.md, "Stars and names".
    using_star_order: Literal["standard", "left_position", "left_order"] = "standard"
    # The modifiers a star (`*`, `t.*`) takes, each meaning what DuckDB's
    # does: "except" (`* EXCEPT (c)`, DuckDB's and Snowflake's EXCLUDE) drops
    # the named columns, "replace" (`* REPLACE (e AS c)`) puts the expression
    # in its column's place under its name, "rename" (`* RENAME (c AS d)`)
    # renames a column in place; every other column keeps its position. Each
    # names a column of the star's own input, and a star whose modifiers name
    # a column twice, or a name that is no single column, stays opaque, so the
    # order engines apply them in (Snowflake: EXCLUDE, REPLACE, RENAME) and an
    # unmatched name (an error, or ignored by ClickHouse) never matter. A
    # modifier not listed (Snowflake's ILIKE, ClickHouse's APPLY and
    # COLUMNS('re'), DuckDB's COLUMNS) leaves the select opaque, as does any
    # modifier in PostgreSQL, MySQL, SQLite, Trino, Redshift, Hive and Oracle,
    # which have none. Certified as `star_modifier(KIND)`. docs/dialects.md,
    # "Stars and names".
    star_modifiers: tuple[StarModifier, ...] = ()
    # Identifiers are case-sensitive (ClickHouse). Only star modifiers read
    # it: a name that matches a column only up to case is ignored there, not
    # an error, so the modifier must spell its column exactly.
    case_sensitive_names: bool = False
    unique_keys: KeyTrust = "enforced"
    foreign_keys: KeyTrust = "enforced"
    # CHECK constraints. Where the dialect has none (Snowflake, BigQuery,
    # Redshift, Trino), one in the SQL describes a table another engine holds.
    check_constraints: KeyTrust = "enforced"
    # A PRIMARY KEY column is NOT NULL.
    primary_key_not_null: bool = True
    # A column-level `REFERENCES` is enforced (MySQL before 9.0 parses and ignores it).
    inline_references: bool = True
    # The table ENGINEs that enforce foreign keys (lower-cased), None for every table.
    foreign_key_engines: frozenset[str] | None = None
    # An ENUM's members lose their trailing spaces (MySQL). An ENUM holds only
    # its members: MySQL's '' for any other value, outside strict mode or
    # under INSERT IGNORE, is out of scope (docs/dialects.md).
    enum_strips_trailing_spaces: bool = False
    # A zero-length string is NULL (Oracle): the literal '' is NULL.
    empty_string_is_null: bool = False
    # `EXCEPT ALL` and `INTERSECT ALL` exist. Only gates suggesting them, so
    # it is no soundness claim and is not certified: a wrong True suggests SQL
    # the engine rejects, never a wrong proof.
    set_operations_all: bool = False
    # The type each function returns whatever its arguments' types, by the
    # SQLGlot node it parses to: a select item that is such a call has that
    # type, as a column declared with it would. Only where every argument type
    # the engine accepts gives the same result type (`date_trunc` keeps its
    # input's type, so it is not here). Certified with the engine's own type
    # function (`scripts/certify_dialects.py`); a dialect without one claims none.
    # A function SQLGlot parses as `Anonymous` is keyed `Anonymous:<lowercase name>`.
    result_types: tuple[tuple[str, str], ...] = ()
    # The type of a function whose result type follows one argument's, by the
    # SQLGlot node, the argument's key in the node, and the result type for
    # each argument type (`result_type(Node,ARGTYPE)=TYPE`), as the engine
    # names them; `("*", "=")` makes any other argument type the result's
    # (`result_type(Node,*)==`). An argument of a type not listed, or of
    # unknown type, leaves the call untyped. Certified like `result_types`.
    argument_result_types: tuple[tuple[str, str, tuple[tuple[str, str], ...]], ...] = ()
    # Hash functions modelled as strict and total, by SQLGlot node: NULL
    # exactly when the argument is. SQLGlot parses a hex-text hash as `MD5`,
    # `SHA` (sha1) or `SHA2` and a raw-bytes one as `MD5Digest`, `SHA1Digest`
    # or `SHA2Digest`, though ClickHouse's `SHA1`/`SHA256` (bytes) parse as
    # `SHA`/`SHA2`. None is standard SQL, so each dialect claims its own.
    # `sha2(x, n)` where `n` is free is NULL for an unsupported `n` in MySQL,
    # Spark and Hive, so `SHA2` is claimed only where the length is fixed.
    hash_functions: tuple[str, ...] = ()
    # The type of a number literal that is not an integer, by kind, as the
    # engine names the type (`literal_type(KIND)=TYPE`): "decimal", a literal
    # written with a point (`0.1`), and "exponent", one written with an exponent
    # (`1e0`). An exact type compares by value; a float rounds. A literal of a
    # kind not listed has no type claimed, so it types and binds nothing.
    # Certified with the engine's type function (`scripts/certify_dialects.py`),
    # else cited, else a best guess from memory marked tentative (ADR 0007).
    # An integer literal is an INT where it fits, else a BIGINT, in every dialect.
    literal_types: tuple[tuple[str, str], ...] = ()
    # The type a VALUES column has when every non-NULL value in it is a
    # literal of one kind (NULL does not change it), by kind, as the engine
    # names the type (`values_type(KIND)=TYPE`): "string"; "integer", each
    # value within INTEGER's range; "bigint", each within BIGINT's and one
    # beyond INTEGER's (the column has its widest row's type); "decimal", each
    # written `d.f` with a whole part that does not start with 0, a type
    # DECIMAL(p, s) of the widest whole part and scale. A kind not listed, a
    # column of mixed kinds, of any other literal (a boolean, an exponent, a
    # whole part 0, an integer beyond BIGINT) and of any expression stay untyped.
    # A string type claims only that it is text: whether it compares by
    # identity is `text_is_binary`, as for a declared column.
    values_types: tuple[tuple[str, str], ...] = ()
    # The columns, in order, that `SELECT * FROM f(...)` returns for a table
    # function (or UNNEST, as `unnest`) of one argument list, by lower-case
    # name (`table_function(NAME)=COLUMNS`): whatever its arguments, and
    # whether or not the alias lists column names, which rename the leading
    # columns. A function not listed, an UNNEST of several arguments or WITH
    # ORDINALITY has columns not known without the data or the engine. So has
    # one whose columns follow its argument's type: Spark's `explode` has `col`
    # for an array and `key`, `value` for a map. An UNNEST of a list of
    # structs is the one exception no entry can state: it is one column here
    # (named by the alias), though BigQuery and Redshift spread the struct's
    # fields over columns (docs/dialects.md).
    table_functions: tuple[tuple[str, tuple[str, ...]], ...] = ()
    # The one-column functions of `table_functions` whose column an alias with
    # no column list names, as DuckDB does (`range(3) AS r` is the column `r`).
    # Not one whose column the engine names itself (Spark's `range(3) AS r` is
    # still `id`).
    alias_named_table_functions: tuple[str, ...] = ()

    @property
    def rely(self) -> bool:
        """Whether the dialect marks an informational constraint trusted with `RELY`."""
        return "rely" in (self.unique_keys, self.foreign_keys)


# The casts every engine keeps apart, by type family (`DialectSemantics.casts`):
# an integer or decimal written as text in its one canonical form (a decimal
# at its declared scale or without trailing zeros, either way one text per
# value), a boolean as 1 and 0 or as text, a date, time or timestamp as ISO
# text with every fraction of a second it has, a DATE as its midnight in a
# timestamp with no zone. Each dialect states its own; tentative where unprobed.
_CASTS: tuple[tuple[TypeFamily, CastTarget, CastKind], ...] = (
    ("integer", "text", "injective"),
    ("decimal", "text", "injective"),
    ("boolean", "integer", "injective"),
    ("boolean", "text", "injective"),
    ("date", "text", "injective"),
    ("time", "text", "injective"),
    ("timestamp", "text", "injective"),
    ("date", "timestamp", "injective"),
)
# A DATE as its midnight in the session zone: two dates are two instants in every zone.
_DATE_TO_INSTANT: tuple[TypeFamily, CastTarget, CastKind] = ("date", "timestamptz", "injective")
# A UUID as its canonical lower-case hyphenated text.
_UUID_TO_TEXT: tuple[TypeFamily, CastTarget, CastKind] = ("uuid", "text", "injective")
# A cast into text shorter than the value raises (or ignores the length) rather than truncate.
_SIZED_TEXT_KEEPS: tuple[TypeFamily, CastTarget, CastKind] = ("text", "sized text", "widening")


# Spark 4 and Databricks under ANSI mode, their default (ADR 0006): overflow
# and a bad CAST raise. Apache Spark's docs say `div` by zero is NULL and do
# not say a failed implicit cast in a comparison raises; Databricks's say
# both raise (docs/dialect-provenance.json).
_SPARK = DialectSemantics(
    checked_arithmetic=True,
    casts_raise=False,
    text_is_binary=True,  # UTF8_BINARY is the default collation.
    zoned_timestamp_is_instant=True,
    # Tentative: a DATE beside a TIMESTAMP (an instant) is its midnight in
    # the session zone, beside a TIMESTAMP_NTZ its midnight. A cast into
    # VARCHAR(n) is not claimed to keep the text.
    casts=(*_CASTS, _DATE_TO_INSTANT),
    pipes="strict",
    concat="strict",
    concat_ws="skips-null",
    # Certified on Spark 4.3, not Databricks (`databricks` below drops them).
    checked_sum=True,
    greatest="skips-null",
    subscript_strict=True,
    unique_keys="rely",
    foreign_keys="rely",
    # CHECKs are enforced (the default): only Delta tables declare one, and
    # Delta rejects a write that violates it and checks existing rows before
    # `ALTER TABLE ... ADD CONSTRAINT` adds one (docs/dialect-provenance.json).
    set_operations_all=True,
    # Tentative. Not SHA2: `sha2(x, n)` is NULL for an unsupported `n`.
    # Not `concat`, `||` or `reverse` of arrays (arrays), nor `datediff`
    # (INT for two arguments, BIGINT for three).
    result_types=(
        ("MD5", "STRING"), ("SHA", "STRING"),
        *((node, "STRING") for node in ("Lower", "Upper", "Trim", "Replace", "Left", "Right", "Substring", "Pad", "Repeat", "Initcap", "SplitPart", "Translate", "Overlay", "Chr", "ConcatWs", "RegexpReplace", "RegexpExtract", "RegexpSubstr", "Dayname", "Monthname", "TimeToStr", "ToChar",)),
        *((node, "INT") for node in ("Length", "StrPosition", "Ascii", "BitLength", "Anonymous:octet_length", "Year", "Month", "Day", "Hour", "Minute", "Second", "Quarter", "DayOfWeek", "DayOfYear", "Week",)),
        *((node, "BOOLEAN") for node in ("RegexpLike", "StartsWith", "EndsWith", "Contains",)),
        *((node, "DOUBLE") for node in ("Ln", "Exp", "Sqrt", "Pow", "Log", "Sin", "Cos", "Tan", "Asin", "Acos", "Atan", "Atan2", "Sign",)),
        *((node, "DATE") for node in ("LastDay", "DateTrunc",)),
        *((node, "TIMESTAMP") for node in ("TimestampTrunc",)),
    ),
    argument_result_types=(
        ("DPipe", "this", (("STRING", "STRING"),)),
        ("Reverse", "this", (("STRING", "STRING"),)),
        ("Abs", "this", (("*", "="),)),
    ),
    hash_functions=("MD5", "SHA"),
    values_types=(("string", "string"), ("integer", "int"), ("bigint", "bigint"), ("decimal", "decimal")),
    literal_types=(("decimal", "DECIMAL"), ("exponent", "DOUBLE")),
    # `* EXCEPT (c)`, and `* EXCEPT (s.f)` drops the field f of a struct s
    # (probed by hand on Spark 4.3); no REPLACE or RENAME.
    star_modifiers=("except",),
    # Tentative. `range(n)` has the one column `id`, whatever its alias. Not
    # `explode`, `posexplode` or `inline`: an array, a map or a struct gives
    # different columns, and the SQL alone does not say which it reads.
    table_functions=(("range", ("id",)),),
)

# What `json_each` and `json_tree` return, in DuckDB and SQLite alike.
_JSON_TABLE_COLUMNS = ("key", "value", "type", "atom", "id", "parent", "fullkey", "path")

_SEMANTICS: dict[str, DialectSemantics] = {
    "duckdb": DialectSemantics(
        # A DATE compared with a TIMESTAMP is its midnight; with a TIMESTAMP
        # WITH TIME ZONE, its midnight in the session zone. VARCHAR(n) ignores
        # its length.
        casts=(*_CASTS, _DATE_TO_INSTANT, _UUID_TO_TEXT, _SIZED_TEXT_KEEPS),
        checked_arithmetic=True,
        checked_sum=True,
        text_is_binary=True,
        zoned_timestamp_is_instant=True,
        pipes="strict",
        concat="skips-null",
        concat_ws="skips-null",
        greatest="skips-null",
        subscript_strict=True,
        using_star_order="left_position",
        set_operations_all=True,
        star_modifiers=("except", "replace", "rename"),
        result_types=(
            *((node, "VARCHAR") for node in (
                "MD5", "SHA", "SHA2", "Lower", "Upper", "Trim", "Replace", "Left", "Right", "Substring", "ConcatWs", "Dayname", "Monthname",
                "Pad", "RegexpReplace", "Reverse", "SplitPart", "Translate", "Overlay", "Chr", "TimeToStr", "ArrayToString", "Format",
                "Anonymous:nfc_normalize",
            )),
            *((node, "BIGINT") for node in (
                "Length", "StrPosition", "Year", "Month", "Day", "Hour", "Minute", "Second", "Quarter", "Week", "DayOfWeek",
                "DayOfYear", "DayOfWeekIso", "DateDiff", "BitLength", "Anonymous:octet_length", "Anonymous:strlen",
            )),
            *((node, "DOUBLE") for node in ("Ln", "Exp", "Sqrt", "Pow", "Log", "Sin", "Cos", "Tan", "Asin", "Acos", "Atan", "Atan2")),
            *((node, "BOOLEAN") for node in (
                "RegexpLike", "RegexpFullMatch", "StartsWith", "EndsWith", "Contains", "Anonymous:prefix", "Anonymous:suffix",
            )),
            ("Ascii", "INTEGER"), ("Sign", "TINYINT"), ("LastDay", "DATE"), ("DateFromParts", "DATE"),
        ),
        # Not `regexp_extract` (a STRUCT for a list of group names), `concat` or `repeat` of a list.
        argument_result_types=(
            ("TimestampTrunc", "this", (
                *((source, "TIMESTAMP") for source in ("DATE", "TIMESTAMP", "TIMESTAMP_S", "TIMESTAMP_MS", "TIMESTAMP_NS")),
                ("TIMESTAMP WITH TIME ZONE", "TIMESTAMP WITH TIME ZONE"), ("INTERVAL", "INTERVAL"),
            )),
            ("DPipe", "this", (("VARCHAR", "VARCHAR"),)),
            ("Repeat", "this", (("VARCHAR", "VARCHAR"), ("BLOB", "BLOB"))),
            ("Abs", "this", (("*", "="),)),
        ),
        hash_functions=("MD5", "SHA", "SHA2"),
        values_types=(("string", "VARCHAR"), ("integer", "INTEGER"), ("bigint", "BIGINT"), ("decimal", "DECIMAL")),
        literal_types=(("decimal", "DECIMAL"), ("exponent", "DOUBLE")),
        table_functions=(
            ("json_each", _JSON_TABLE_COLUMNS), ("json_tree", _JSON_TABLE_COLUMNS),
            ("range", ("range",)), ("generate_series", ("generate_series",)), ("unnest", ("unnest",)),
        ),
        alias_named_table_functions=("range", "generate_series", "unnest"),
    ),
    "postgres": DialectSemantics(
        # Tentative: date = timestamp(tz) compares the date's midnight. A cast
        # into varchar(n) truncates silently, so it is not listed.
        casts=(*_CASTS, _DATE_TO_INSTANT, _UUID_TO_TEXT),
        checked_arithmetic=True,
        checked_division=True,
        checked_sum=True,
        text_is_binary=True,
        unscaled_decimal=True,
        zoned_timestamp_is_instant=True,
        pipes="lenient",  # `ARRAY[1] || NULL` is `{1}`.
        concat="skips-null",
        concat_ws="skips-null",
        greatest="skips-null",
        subscript_strict=True,
        set_operations_all=True,
        # `sha256(x)` returns bytea: SHA2Digest. No Postgres SQL parses to SHA or SHA2.
        # Tentative beyond the hashes (probed by hand on 18.6, not certified).
        # No `year`, `last_day`, `datediff` or `dayname`: Postgres has none.
        result_types=(
            ("MD5", "TEXT"), ("SHA2Digest", "BYTEA"),
            *((node, "TEXT") for node in ("Lower", "Upper", "Trim", "Replace", "Left", "Right", "Substring", "Pad", "Repeat", "Reverse", "Initcap", "SplitPart", "Translate", "Overlay", "Normalize", "Chr", "Concat", "ConcatWs", "Format", "ArrayToString", "RegexpReplace", "RegexpSubstr", "TimeToStr",)),
            *((node, "INTEGER") for node in ("Length", "StrPosition", "BitLength", "Ascii", "Anonymous:octet_length",)),
            *((node, "DOUBLE PRECISION") for node in ("Sin", "Cos", "Tan", "Asin", "Acos", "Atan", "Atan2",)),
            *((node, "BOOLEAN") for node in ("RegexpLike", "StartsWith",)),
            *((node, "DATE") for node in ("Anonymous:make_date",)),
        ),
        # `date_trunc` of a DATE is a TIMESTAMPTZ; `ln` and the like keep a NUMERIC.
        argument_result_types=(
            ("TimestampTrunc", "this", (("DATE", "TIMESTAMP WITH TIME ZONE"), ("TIMESTAMP", "TIMESTAMP"), ("TIMESTAMP WITH TIME ZONE", "TIMESTAMP WITH TIME ZONE"), ("INTERVAL", "INTERVAL"),)),
            ("DPipe", "this", (("TEXT", "TEXT"), ("VARCHAR", "TEXT"),)),
            ("Abs", "this", (("*", "="),)),
            ("Ln", "this", (("SMALLINT", "DOUBLE PRECISION"), ("INTEGER", "DOUBLE PRECISION"), ("BIGINT", "DOUBLE PRECISION"), ("REAL", "DOUBLE PRECISION"), ("DOUBLE PRECISION", "DOUBLE PRECISION"), ("NUMERIC", "NUMERIC"),)),
            ("Exp", "this", (("SMALLINT", "DOUBLE PRECISION"), ("INTEGER", "DOUBLE PRECISION"), ("BIGINT", "DOUBLE PRECISION"), ("REAL", "DOUBLE PRECISION"), ("DOUBLE PRECISION", "DOUBLE PRECISION"), ("NUMERIC", "NUMERIC"),)),
            ("Sqrt", "this", (("SMALLINT", "DOUBLE PRECISION"), ("INTEGER", "DOUBLE PRECISION"), ("BIGINT", "DOUBLE PRECISION"), ("REAL", "DOUBLE PRECISION"), ("DOUBLE PRECISION", "DOUBLE PRECISION"), ("NUMERIC", "NUMERIC"),)),
            ("Sign", "this", (("SMALLINT", "DOUBLE PRECISION"), ("INTEGER", "DOUBLE PRECISION"), ("BIGINT", "DOUBLE PRECISION"), ("REAL", "DOUBLE PRECISION"), ("DOUBLE PRECISION", "DOUBLE PRECISION"), ("NUMERIC", "NUMERIC"),)),
        ),
        hash_functions=("MD5", "SHA2Digest"),
        # A numeric literal with a point is an unscaled NUMERIC: no decimal is claimed.
        values_types=(("string", "text"), ("integer", "integer"), ("bigint", "bigint")),
        # A numeric constant with a point or an exponent is a NUMERIC (an unscaled one).
        literal_types=(("decimal", "numeric"), ("exponent", "numeric")),
        # Certified on Postgres 18.6 (docs/dialect-provenance.json). A function returning a base
        # type has one column, named by the function or, for an alias with no
        # column list, by the alias (`alias_named_table_functions`); one with a
        # single named OUT parameter has that name whatever the alias
        # (`jsonb_array_elements(x) AS r` is `value`), and one with several is
        # a record of them. Not an array of rows (`unnest` spreads its fields),
        # not several arguments (`unnest(a, b)`), not `WITH ORDINALITY`.
        table_functions=(
            ("generate_series", ("generate_series",)), ("unnest", ("unnest",)),
            ("regexp_split_to_table", ("regexp_split_to_table",)),
            *((name, ("value",)) for name in (
                "jsonb_array_elements", "json_array_elements", "jsonb_array_elements_text", "json_array_elements_text",
            )),
            *((name, ("key", "value")) for name in ("jsonb_each", "json_each", "jsonb_each_text", "json_each_text")),
        ),
        alias_named_table_functions=("generate_series", "unnest", "regexp_split_to_table"),
    ),
    "mysql": DialectSemantics(
        # Tentative: a DATE beside a DATETIME is its midnight. Not TIMESTAMP:
        # it is compared as a local DATETIME, and the fall-back hour gives two
        # instants one local time. A CAST to text is a CHAR, compared ignoring
        # case, so its entries never make a key.
        casts=_CASTS,
        # `*` over USING: the USING columns first, in the left input's order (probed, 8.4).
        using_star_order="left_order",
        # MySQL under its default strict sql_mode only (docs/dialects.md), so
        # a comparison of non-null operands is non-null. Not `checked_arithmetic`:
        # `-x` of the least BIGINT is an exact DECIMAL rather than an error, and
        # division by zero is NULL in any mode.
        # `sum` of integers is an exact DECIMAL, and a DOUBLE holds no
        # infinity or NaN (a DOUBLE sum that overflows is 0).
        checked_sum=True,
        # Not `text_is_binary`: the default collations ignore case (and
        # accents, and some trailing spaces).
        zoned_timestamp_is_instant=True,  # TIMESTAMP is converted to UTC.
        concat="strict",
        concat_ws="skips-null",
        greatest="strict",
        # Not `subscript_strict`: MySQL has no `xs[i]`.
        inline_references=False,
        foreign_key_engines=frozenset({"innodb", "ndb", "ndbcluster"}),
        enum_strips_trailing_spaces=True,
        set_operations_all=True,  # Since 8.0.31.
        # No type function to certify result types with. Not SHA2: its length is free.
        hash_functions=("MD5", "SHA"),
        # Tentative (probed by hand on 8.4, not certified). A text result
        # carries its argument's length and collation, so only `regexp_replace`
        # (always LONGTEXT) is claimed among them. `year()` is a YEAR.
        result_types=(
            *((node, "INT") for node in ("Length", "BitLength", "StrPosition", "Ascii", "Anonymous:octet_length", "Month", "Day", "Hour", "Minute", "Second", "Quarter", "Week", "DayOfWeek", "DayOfYear", "DateDiff", "RegexpLike",)),
            *((node, "DOUBLE") for node in ("Ln", "Exp", "Sqrt", "Pow", "Log", "Sin", "Cos", "Tan", "Asin", "Acos", "Atan", "Atan2",)),
            *((node, "BIGINT") for node in ("Sign",)),
            *((node, "YEAR") for node in ("Year",)),
            *((node, "DATE") for node in ("LastDay",)),
            *((node, "LONGTEXT") for node in ("RegexpReplace",)),
        ),
        argument_result_types=(
            ("Abs", "this", (("*", "="),)),
        ),
        # Every integer literal is a BIGINT. MySQL spells a row `ROW(...)`, which is not lowered.
        values_types=(("string", "varchar"), ("integer", "bigint"), ("bigint", "bigint"), ("decimal", "decimal")),
        literal_types=(("decimal", "DECIMAL"), ("exponent", "DOUBLE")),
    ),
    "snowflake": DialectSemantics(
        # Tentative (docs/dialect-provenance.json); ILIKE is opaque.
        star_modifiers=("except", "replace", "rename"),
        # Tentative: a DATE beside a TIMESTAMP_NTZ (TIMESTAMP and DATETIME by
        # default) is its midnight. Not TIMESTAMP_TZ: it keeps the zone. Not a
        # time or timestamp as text: the default output formats drop digits
        # (`HH24:MI:SS`, `.FF3`). A cast into VARCHAR(n) raises for a longer value.
        casts=(*(entry for entry in _CASTS if entry[0] not in ("time", "timestamp")), _SIZED_TEXT_KEEPS),
        # Not `checked_arithmetic`: its docs never say integer overflow raises.
        checked_division=True,
        text_is_binary=True,  # With no COLLATE, text compares by its UTF-8 representation.
        pipes="strict",
        concat="strict",
        concat_ws="strict",  # `concat_ws(',', 'a', NULL)` is NULL.
        unique_keys="rely",
        foreign_keys="rely",
        check_constraints="unenforced",
        # Tentative (docs/dialect-provenance.json). `md5_binary` is MD5Digest.
        # Tentative, from its docs. `ln` and the like are FLOAT but for a DECFLOAT.
        result_types=(
            ("MD5", "VARCHAR"), ("SHA", "VARCHAR"), ("MD5Digest", "BINARY"),
            *((node, "VARCHAR") for node in ("Lower", "Upper", "Trim", "Replace", "Repeat", "Translate", "Initcap", "SplitPart", "RegexpReplace", "RegexpExtract", "Chr", "Dayname", "Monthname", "ToChar",)),
            *((node, "NUMBER") for node in ("Length", "StrPosition", "Ascii", "Year", "Month", "Day", "DateDiff",)),
            *((node, "FLOAT") for node in ("Ln", "Exp", "Sqrt", "Pow", "Log", "Sin", "Cos", "Tan", "Asin", "Acos", "Atan", "Atan2",)),
            *((node, "BOOLEAN") for node in ("RegexpLike", "StartsWith", "EndsWith", "Contains",)),
            *((node, "DATE") for node in ("LastDay",)),
        ),
        # VARCHAR or BINARY, as the argument is.
        argument_result_types=(
            ("Pad", "this", (("*", "="),)),
            ("Substring", "this", (("*", "="),)),
            ("Left", "this", (("*", "="),)),
            ("Right", "this", (("*", "="),)),
            ("Reverse", "this", (("*", "="),)),
            ("TimestampTrunc", "this", (("*", "="),)),
            ("Abs", "this", (("*", "="),)),
            ("DPipe", "this", (("VARCHAR", "VARCHAR"),)),
        ),
        hash_functions=("MD5", "SHA", "MD5Digest"),
        # `0.1` is a NUMBER(1,1) (tentative, from memory); the docs give `1e10` an exact NUMBER(11,0).
        literal_types=(("decimal", "NUMBER"), ("exponent", "NUMBER")),
    ),
    "bigquery": DialectSemantics(
        star_modifiers=("except", "replace"),  # Tentative.
        # Tentative: a DATE beside a DATETIME is its midnight. A cast into
        # STRING(n) raises for a longer value.
        casts=(*_CASTS, _SIZED_TEXT_KEEPS),
        checked_arithmetic=True,
        checked_division=True,
        # Its docs: overflow raises, and NaN or an infinity makes NaN or an infinity.
        checked_sum=True,
        text_is_binary=True,  # With no collation specification, binary collation.
        zoned_timestamp_is_instant=True,
        pipes="strict",
        concat="strict",
        unique_keys="unenforced",
        foreign_keys="unenforced",
        check_constraints="unenforced",
        # Tentative. `md5` and `sha256` return BYTES; `to_hex(md5(x))` parses as MD5.
        # Tentative, from its docs. String functions return STRING or BYTES as
        # their argument is; `floor` and the like of an INT64 are a FLOAT64.
        result_types=(
            ("MD5", "STRING"), ("MD5Digest", "BYTES"), ("SHA1Digest", "BYTES"), ("SHA2Digest", "BYTES"),
            *((node, "INT64") for node in ("Length", "StrPosition", "Ascii", "DateDiff",)),
            *((node, "STRING") for node in ("Chr", "Normalize", "Initcap", "TimeToStr",)),
            *((node, "BOOL") for node in ("RegexpLike", "StartsWith", "EndsWith",)),
            *((node, "FLOAT64") for node in ("Sin", "Cos", "Tan", "Asin", "Acos", "Atan", "Atan2",)),
            *((node, "DATE") for node in ("LastDay",)),
        ),
        argument_result_types=(
            ("Lower", "this", (("*", "="),)),
            ("Upper", "this", (("*", "="),)),
            ("Trim", "this", (("*", "="),)),
            ("Pad", "this", (("*", "="),)),
            ("Reverse", "this", (("*", "="),)),
            ("Left", "this", (("*", "="),)),
            ("Right", "this", (("*", "="),)),
            ("Replace", "this", (("*", "="),)),
            ("Substring", "this", (("*", "="),)),
            ("RegexpReplace", "this", (("*", "="),)),
            ("RegexpExtract", "this", (("*", "="),)),
            ("DPipe", "this", (("*", "="),)),
            ("Abs", "this", (("*", "="),)),
            ("Sign", "this", (("*", "="),)),
            ("DateTrunc", "this", (("*", "="),)),
            ("Ln", "this", (("INT64", "FLOAT64"), ("FLOAT64", "FLOAT64"), ("NUMERIC", "NUMERIC"), ("BIGNUMERIC", "BIGNUMERIC"),)),
            ("Exp", "this", (("INT64", "FLOAT64"), ("FLOAT64", "FLOAT64"), ("NUMERIC", "NUMERIC"), ("BIGNUMERIC", "BIGNUMERIC"),)),
            ("Sqrt", "this", (("INT64", "FLOAT64"), ("FLOAT64", "FLOAT64"), ("NUMERIC", "NUMERIC"), ("BIGNUMERIC", "BIGNUMERIC"),)),
        ),
        hash_functions=("MD5", "MD5Digest", "SHA1Digest", "SHA2Digest"),
        # A decimal is written `NUMERIC '0.1'`: `0.1` is a FLOAT64.
        literal_types=(("decimal", "DOUBLE"), ("exponent", "DOUBLE")),
        # Tentative. `UNNEST(xs) AS x` has the one column `x` (SQLGlot reads the alias as a column list).
        table_functions=(("unnest", ("unnest",)),),
    ),
    "redshift": DialectSemantics(
        # Tentative: a DATE beside a TIMESTAMP or TIMESTAMPTZ is its midnight.
        # A cast into VARCHAR(n) truncates.
        casts=(*_CASTS, _DATE_TO_INSTANT),
        checked_arithmetic=True,
        checked_division=True,
        # Not `checked_sum`: its docs say nothing of a sum that overflows or meets NaN.
        # Not `text_is_binary`: a comparison ignores trailing spaces, in VARCHAR too.
        zoned_timestamp_is_instant=True,
        pipes="strict",
        unique_keys="unenforced",
        foreign_keys="unenforced",
        check_constraints="unenforced",
        # Tentative.
        # Tentative, from its docs and memory. A CHAR argument may give a CHAR.
        # `datediff` parses as TsOrDsDiff.
        result_types=(
            ("MD5", "VARCHAR"), ("SHA", "VARCHAR"),
            *((node, "VARCHAR") for node in ("Lower", "Upper", "Trim", "Replace", "Left", "Right", "Substring", "Pad", "Repeat", "Reverse", "Initcap", "SplitPart", "RegexpReplace", "RegexpExtract", "Concat", "TimeToStr",)),
            *((node, "INTEGER") for node in ("Length", "StrPosition", "Ascii", "Anonymous:octet_length",)),
            *((node, "DOUBLE PRECISION") for node in ("Ln", "Exp", "Sqrt", "Pow", "Log", "Sin", "Cos", "Tan", "Asin", "Acos", "Atan", "Atan2",)),
            *((node, "DATE") for node in ("LastDay",)),
            *((node, "BIGINT") for node in ("TsOrDsDiff",)),
        ),
        argument_result_types=(
            ("Abs", "this", (("*", "="),)),
            ("Sign", "this", (("*", "="),)),
            ("DPipe", "this", (("VARCHAR", "VARCHAR"),)),
            ("TimestampTrunc", "this", (("DATE", "TIMESTAMP"), ("TIMESTAMP", "TIMESTAMP"), ("TIMESTAMP WITH TIME ZONE", "TIMESTAMP WITH TIME ZONE"),)),
        ),
        hash_functions=("MD5", "SHA"),
        # Tentative, from memory: `0.1` is a NUMERIC as in PostgreSQL, `1e0` a DOUBLE PRECISION.
        literal_types=(("decimal", "DECIMAL"), ("exponent", "DOUBLE")),
        # Tentative. Unnesting a SUPER array, `FROM t, t.xs AS x`, has the one column `x` (SQLGlot reads it as an UNNEST).
        table_functions=(("unnest", ("unnest",)),),
    ),
    "databricks": replace(
        _SPARK, checked_division=True, casts_raise=True,
        # Certified on Apache Spark only; Databricks's docs do not say a sum meets NaN as a value.
        checked_sum=False, greatest=None, subscript_strict=False,
    ),
    "spark": _SPARK,
    "hive": DialectSemantics(casts_raise=False, pipes="strict", concat="strict", unique_keys="unenforced", foreign_keys="unenforced",
        # Tentative: a DATE beside a TIMESTAMP is its midnight. A cast into
        # VARCHAR(n) truncates.
        casts=_CASTS,
        check_constraints="unenforced",
        # Tentative. Not SHA2: `sha2(x, n)` is NULL for an unsupported `n`.
        # Tentative, from its docs and memory. Not `concat` (BINARY of BINARY);
        # `last_day` is a STRING.
        result_types=(
            ("MD5", "STRING"), ("SHA", "STRING"),
            *((node, "STRING") for node in ("Lower", "Upper", "Trim", "Replace", "Substring", "Pad", "Repeat", "Reverse", "Initcap", "Translate", "Chr", "ConcatWs", "RegexpReplace", "RegexpExtract", "TimeToStr", "LastDay",)),
            *((node, "INT") for node in ("Length", "StrPosition", "Ascii", "Year", "Month", "Day", "Hour", "Minute", "Second", "Quarter", "DateDiff",)),
            *((node, "BOOLEAN") for node in ("RegexpLike",)),
            *((node, "DOUBLE") for node in ("Ln", "Exp", "Sqrt", "Pow", "Log", "Sin", "Cos", "Tan", "Asin", "Acos", "Atan",)),
        ),
        argument_result_types=(
            ("Abs", "this", (("*", "="),)),
        ),
        hash_functions=("MD5", "SHA"),
        # A decimal literal is a DOUBLE unless it has a `BD` suffix.
        literal_types=(("decimal", "DOUBLE"), ("exponent", "DOUBLE")),
    ),
    # SQLite claims no function result type: a value's type is its own
    # (storage class), not its expression's.
    "sqlite": DialectSemantics(
        # No `casts`: SQLite has no date or time type, and a column's declared
        # type does not bound the storage classes of its values.
        pipes="strict",
        concat_ws="skips-null",
        using_star_order="left_position",
        # Foreign keys are checked only under `PRAGMA foreign_keys = ON`, off by default.
        foreign_keys="unenforced",
        # Only an INTEGER PRIMARY KEY (the rowid) is never NULL.
        primary_key_not_null=False,
        table_functions=(("json_each", _JSON_TABLE_COLUMNS), ("json_tree", _JSON_TABLE_COLUMNS)),
        # A number with a point or an exponent is a REAL, a float.
        literal_types=(("decimal", "real"), ("exponent", "real")),
    ),
    # A ClickHouse primary key orders and indexes a table; it never rejects a duplicate.
    # Its `MD5`/`SHA1`/`SHA256` return FixedString bytes, wrapped in Nullable
    # for a Nullable argument: a type that follows the argument, so no result
    # type is claimed.
    "clickhouse": DialectSemantics(
        # EXCEPT and REPLACE without STRICT ignore a name no column has
        # (probed); APPLY and COLUMNS('re') are opaque.
        star_modifiers=("except", "replace"),
        case_sensitive_names=True,
        # Tentative: a Date beside a DateTime or DateTime64 is its midnight.
        casts=(*_CASTS, _UUID_TO_TEXT),
        concat_ws="strict", unique_keys="unenforced", foreign_keys="unenforced", hash_functions=("MD5Digest", "SHA", "SHA2"),
        # Tentative (probed by hand on 26.10, not certified): of a Nullable or
        # LowCardinality argument, the result is wrapped alike. Not `abs`
        # (Int32 gives UInt32) or `date_trunc` (by the unit).
        result_types=(
            *((node, "UInt64") for node in ("Length", "StrPosition", "Anonymous:octet_length",)),
            *((node, "String") for node in ("Lower", "Upper", "Trim", "Replace", "Left", "Right", "Substring", "Pad", "Repeat", "Reverse", "Initcap", "Translate", "Overlay", "Concat", "ConcatWs", "DPipe", "RegexpReplace", "RegexpExtract", "Monthname", "TimeToStr",)),
            *((node, "UInt8") for node in ("RegexpLike", "Month", "Day",)),
            *((node, "UInt16") for node in ("Year",)),
            *((node, "Int32") for node in ("Ascii",)),
            *((node, "Float64") for node in ("Ln", "Exp", "Sqrt", "Pow", "Log", "Sin", "Cos", "Tan", "Asin", "Acos", "Atan", "Atan2",)),
            *((node, "Int8") for node in ("Sign",)),
            *((node, "Date") for node in ("LastDay",)),
            *((node, "Int64") for node in ("DateDiff",)),
        ),
        literal_types=(("decimal", "Float64"), ("exponent", "Float64")),
    ),
    "oracle": DialectSemantics(
        # Tentative: a DATE beside a TIMESTAMP keeps its time of day. Not
        # TIMESTAMP WITH TIME ZONE: it keeps the zone. Not a date, time or
        # timestamp as text: the default NLS formats drop the time of day and
        # two digits of the year.
        casts=tuple(entry for entry in _CASTS if entry[0] not in ("date", "time", "timestamp") or entry[1] != "text"),
        empty_string_is_null=True,
        # Tentative, from its docs and memory: text functions return VARCHAR2
        # or CLOB as their argument is, math functions keep NUMBER or a binary float.
        result_types=(
            *((node, "NUMBER") for node in ("Length", "StrPosition", "Ascii", "Sign",)),
            *((node, "VARCHAR2") for node in ("Chr", "ToChar",)),
            *((node, "DATE") for node in ("LastDay", "DateTrunc",)),
        ),
        argument_result_types=(
            ("Lower", "this", (("*", "="),)),
            ("Upper", "this", (("*", "="),)),
            ("Initcap", "this", (("*", "="),)),
            ("Trim", "this", (("*", "="),)),
            ("Pad", "this", (("*", "="),)),
            ("Replace", "this", (("*", "="),)),
            ("Substring", "this", (("*", "="),)),
            ("Translate", "this", (("*", "="),)),
            ("RegexpReplace", "this", (("*", "="),)),
            ("RegexpSubstr", "this", (("*", "="),)),
            ("Abs", "this", (("*", "="),)),
            ("Ln", "this", (("*", "="),)),
            ("Exp", "this", (("*", "="),)),
            ("Sqrt", "this", (("*", "="),)),
            ("Sin", "this", (("*", "="),)),
            ("Cos", "this", (("*", "="),)),
            ("Tan", "this", (("*", "="),)),
            ("Asin", "this", (("*", "="),)),
            ("Acos", "this", (("*", "="),)),
            ("Atan", "this", (("*", "="),)),
        ),
        # A number literal without an `f` or `d` suffix is a NUMBER, point or exponent alike.
        literal_types=(("decimal", "NUMBER"), ("exponent", "NUMBER")),
    ),
    # Trino has no constraint but NOT NULL: its CREATE TABLE rejects a key, so
    # one in the SQL describes a table some other engine holds.
    "trino": DialectSemantics(
        # Tentative: a DATE beside a TIMESTAMP(p) is its midnight. Not
        # TIMESTAMP WITH TIME ZONE: it keeps the zone. A cast into varchar(n)
        # truncates.
        casts=(*_CASTS, _UUID_TO_TEXT),
        checked_arithmetic=True,
        checked_division=True,
        checked_sum=True,
        # VARCHAR compares by code point and Trino has no collations.
        text_is_binary=True,
        # Not `zoned_timestamp_is_instant`: a TIMESTAMP WITH TIME ZONE keeps
        # its zone, and `CAST(ts AS VARCHAR)` writes it.
        # Unlike Postgres, a NULL array or element operand makes `||` NULL too.
        pipes="strict",
        concat="strict",
        greatest="strict",
        # NULL for a NULL array or map; an index out of range raises.
        subscript_strict=True,
        # Not modelled: it skips a NULL VARCHAR, but its ARRAY(VARCHAR)
        # overload is NULL for a NULL array, and SQLGlot parses both alike.
        unique_keys="unenforced",
        foreign_keys="unenforced",
        check_constraints="unenforced",
        set_operations_all=True,
        # `md5`/`sha1`/`sha256` take and return VARBINARY.
        # Beyond the hashes, tentative (probed by hand on 484, not certified).
        # A text result keeps its argument's length, so only those that lose it
        # are fixed; `repeat` is an array function.
        result_types=(
            ("MD5Digest", "VARBINARY"), ("SHA", "VARBINARY"), ("SHA2Digest", "VARBINARY"),
            *((node, "BIGINT") for node in ("Length", "StrPosition", "Year", "Month", "Day", "Hour", "Minute", "Second", "Quarter", "DayOfWeek", "DayOfYear", "DateDiff",)),
            *((node, "VARCHAR") for node in ("Pad", "Translate", "Concat", "ConcatWs", "Normalize", "TimeToStr",)),
            *((node, "BOOLEAN") for node in ("RegexpLike", "StartsWith",)),
            *((node, "DOUBLE") for node in ("Ln", "Exp", "Sqrt", "Pow", "Log", "Sin", "Cos", "Tan", "Asin", "Acos", "Atan", "Atan2",)),
            *((node, "DATE") for node in ("LastDay",)),
        ),
        argument_result_types=(
            ("Abs", "this", (("*", "="),)),
            ("TimestampTrunc", "this", (("*", "="),)),
            ("Upper", "this", (("*", "="),)),
            ("Lower", "this", (("*", "="),)),
            ("Reverse", "this", (("*", "="),)),
            ("DPipe", "this", (("VARCHAR", "VARCHAR"),)),
        ),
        hash_functions=("MD5Digest", "SHA", "SHA2Digest"),
        # A string is `varchar(n)` for its longest value.
        values_types=(("string", "varchar"), ("integer", "integer"), ("bigint", "bigint"), ("decimal", "decimal")),
        literal_types=(("decimal", "DECIMAL"), ("exponent", "DOUBLE")),
        # Certified on Trino 484 (docs/dialect-provenance.json). `UNNEST(xs) AS u(x)` of one
        # array has the one column `x`: Trino requires a column list to name it
        # (an unaliased column has no name), and rejects one of another length.
        # Not an array of rows (one column per field), a map (`k`, `v`), several
        # arguments, nor `WITH ORDINALITY`; an alias list longer than one name
        # reads as one of those.
        table_functions=(("unnest", ("unnest",)),),
    ),
}


# The dialects whose semantics are argued here (docs/dialects.md).
MODELLED_DIALECTS = frozenset(_SEMANTICS)


def semantics(dialect: str) -> DialectSemantics:
    """The semantics of a SQLGlot dialect name; cautious defaults for one not listed."""
    return _SEMANTICS.get(dialect.lower(), DialectSemantics())
