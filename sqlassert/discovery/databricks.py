"""Databricks (Unity Catalog): the standard discovery, over `databricks-sql-connector`.

Unity Catalog's `information_schema` has every standard view this reads, so
only the session query and the parameter style (`?`) differ. Databricks has
no unique indexes. Primary and
foreign keys are informational: they hold only under
`trust_unenforced_keys` (`dialects.py`); the `RELY` a constraint may carry is
not read. Names qualified by another catalog are not looked up.

A Delta table checks its CHECK constraints on every write, and on the rows
already there when one is added. Unity Catalog's `CHECK_CONSTRAINTS` view
is empty (reserved), so they are read from each table's properties, where
Delta keeps each as `delta.constraints.<name>`. Unprobed: written from the
Databricks documentation, not run against a workspace.
"""

from __future__ import annotations

from collections.abc import Sequence

from sqlassert.discovery.fetcher import DatabaseMetadataError
from sqlassert.discovery.information_schema import InformationSchemaKnowledgeFetcher, quoted

_CHECK_PROPERTY = "delta.constraints."


class DatabricksKnowledgeFetcher(InformationSchemaKnowledgeFetcher):
    type_dialect = "databricks"
    paramstyle = "qmark"
    session_sql = "SELECT current_catalog(), current_schema()"

    def checks(self, catalog: str, schema: str, tables: Sequence[str]) -> list[tuple[str, str]]:
        found: list[tuple[str, str]] = []
        for table in tables:
            name = ".".join(quoted(part, "`") for part in (catalog, schema, table))
            try:
                properties = self._rows(f"SHOW TBLPROPERTIES {name}")
            except DatabaseMetadataError:
                continue  # A table whose properties cannot be read keeps its other facts, without CHECKs.
            found.extend((table, value) for key, value in properties if key.lower().startswith(_CHECK_PROPERTY))
        return found
