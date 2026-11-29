"""The docs site's function table is generated: it is current (`scripts/function_table_docs.py`)."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "function_table_docs.py"


def _script():
    spec = importlib.util.spec_from_file_location("function_table_docs", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_the_generated_function_table_page_is_current():
    module = _script()

    assert module.PAGE.read_text() == module.render(), "run: python scripts/function_table_docs.py"


def test_a_cell_says_its_type_and_whether_it_was_probed():
    module = _script()

    page = module.render()

    assert "| `abs` (Abs) | = arg 0 `e` |" in page  # DuckDB: probed
    assert "| unmodelled (storage class) `e` |" in page  # SQLite: probed
    assert "FLOAT64 `t`" in page  # BigQuery: tentative
