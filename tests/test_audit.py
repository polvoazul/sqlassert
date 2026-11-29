"""`scripts/audit.py`'s unknown-functions section, on a small synthetic input (never the private audit data)."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "audit.py"


def _audit():
    sys.path.insert(0, str(SCRIPT.parent))  # its sibling scripts
    spec = importlib.util.spec_from_file_location("audit", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _problem(message: str, code: str = "unknown-function") -> dict:
    return {"code": code, "message": message}


def test_unknown_functions_are_counted_by_name_most_frequent_first():
    audit = _audit()
    results = [
        {"problems": [_problem("floor() has no result type"), _problem("to_seconds() has no result type"), _problem("x", "other-code")]},
        {"problems": [_problem("FLOOR() has no result type"), _problem("floor() has no result type")]},
        {},
    ]

    assert audit.unknown_functions(results) == [("floor", 3), ("to_seconds", 1)]


def test_the_section_lists_them_and_is_empty_without_any():
    audit = _audit()

    section = audit.unknown_functions_section([{"problems": [_problem("floor() has no result type")]}])

    assert "Unknown functions by count" in section and "<code>floor</code></td><td>1</td>" in section
    assert audit.unknown_functions_section([{"problems": []}]) == ""
