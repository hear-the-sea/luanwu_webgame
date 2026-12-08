"""Regression tests for scripts/check_import_cycles.py."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SCRIPT_PATH = PROJECT_ROOT / "scripts" / "check_import_cycles.py"


def _load_cycle_checker():
    spec = importlib.util.spec_from_file_location("import_cycle_checker", SCRIPT_PATH)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_package_init_relative_import_does_not_create_self_cycle(tmp_path: Path) -> None:
    checker = _load_cycle_checker()
    pkg = tmp_path / "core" / "sample_pkg"
    pkg.mkdir(parents=True)
    init_file = pkg / "__init__.py"
    helper_file = pkg / "helper.py"
    init_file.write_text("from . import helper\n", encoding="utf-8")
    helper_file.write_text("VALUE = 1\n", encoding="utf-8")

    imported = checker._top_level_imports("core.sample_pkg", init_file)
    assert "core.sample_pkg" not in imported
    assert "core.sample_pkg.helper" in imported

    graph = checker.build_graph(tmp_path)
    assert checker._find_cycles(graph) == []
