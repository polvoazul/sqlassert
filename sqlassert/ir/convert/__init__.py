"""Link a parsed SQL program into the framework-independent relational IR.

Declaration and scope discovery happens before lowering. This gives table,
view, and CTE references compiler-like symbol resolution: every occurrence is
a fresh Alias, while all occurrences share one memoized NamedRelation.

The package lowers by responsibility: `parser.IrParser` is the driver, and
each mixin it inherits lowers one part of the SQL.
"""

from sqlassert.ir.convert.parser import IrConversionResult, IrParser

__all__ = ["IrConversionResult", "IrParser"]
