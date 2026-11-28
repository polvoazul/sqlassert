"""Run the dbt CLI with no warehouse: every relation lookup finds nothing.

Used by the vendor audit for adapters other than DuckDB, which compile with
--no-introspect. Macros such as is_incremental() still ask the adapter
whether a relation exists, which needs a connection; answering "it does not
exist" compiles the project as a first build, the same as DuckDB's empty
in-memory database. Column and query lookups are left alone: they still fail
the model, so nothing about a table's columns is invented.

Usage: python dbt_offline.py <dbt arguments>
"""

import sys

from dbt.adapters.base.impl import BaseAdapter
from dbt.cli.main import cli


def _no_relation(self, *args, **kwargs):
    return None


def _no_relations(self, *args, **kwargs):
    return []


def _patch(cls):
    for name, replacement in (("get_relation", _no_relation), ("list_relations_without_caching", _no_relations),
                              ("list_relations", _no_relations)):
        if name in cls.__dict__:
            setattr(cls, name, replacement)
    for subclass in cls.__subclasses__():
        _patch(subclass)


if __name__ == "__main__":
    for module in ("bigquery", "snowflake", "postgres"):
        try:
            __import__(f"dbt.adapters.{module}")
        except ImportError:
            pass
    _patch(BaseAdapter)
    sys.argv[0] = "dbt"
    cli()
