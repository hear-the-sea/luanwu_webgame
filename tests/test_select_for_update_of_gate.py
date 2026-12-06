"""AST gate ensuring select_for_update() chained with select_related() specifies of=..."""

from __future__ import annotations

import ast
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
RUNTIME_APP_DIRS = (
    "accounts",
    "battle",
    "battle_debugger",
    "common",
    "core",
    "gameplay",
    "guests",
    "guilds",
    "trade",
    "websocket",
)

# Narrow, explicitly reviewed sites that intentionally lock the joined parent row
# (e.g. BotProfile -> manor, BotMaintenanceCycle -> profile, ArenaVirtualDemand -> event,
# RaidRun -> attacker/defender). Any new site without `of=self_lock_targets()` (or an explicit
# `of=...`) fails this gate immediately; removing a legacy site must shrink this allowlist too.
INTENTIONAL_PARENT_LOCK_ALLOWLIST: dict[tuple[str, str], int] = {
    ("gameplay/services/arena/virtual_reserve_demand.py", "wake_arena_demands_after_routing_resume"): 1,
    ("gameplay/services/arena/virtual_reserve_fill.py", "_fill_due_reserve"): 1,
    ("gameplay/services/arena/virtual_reserve_fill.py", "_lock_candidates"): 1,
    ("gameplay/services/arena/virtual_reserve_pool.py", "_claim_due_virtual_reserve_growth"): 1,
    ("gameplay/services/arena/virtual_reserve_pool.py", "_defer_unclaimed_growth_business_error"): 1,
    ("gameplay/services/arena/virtual_reserve_pool.py", "_finalize_virtual_reserve_growth"): 1,
    ("gameplay/services/arena/virtual_reserve_pool.py", "_lease_candidate"): 1,
    ("gameplay/services/raid/combat/battle.py", "_load_locked_raid_run"): 1,
    ("gameplay/services/virtual_player_core/arena_healing.py", "run_arena_guest_healing_sweep"): 1,
    ("gameplay/services/virtual_player_core/maintenance_completion.py", "_find_cycle_for_completion"): 1,
    ("gameplay/services/virtual_player_core/maintenance_scheduled_cycles.py", "_open_policy2_scheduled_cycle"): 1,
    (
        "gameplay/services/virtual_player_core/maintenance_scheduled_cycles.py",
        "_record_policy2_scheduled_cycle_result",
    ): 1,
    ("gameplay/services/virtual_player_core/population_runtime.py", "_reactivate_or_create_virtual_player"): 1,
    ("gameplay/services/virtual_player_core/population_runtime.py", "_try_reactivate_retired_player"): 1,
    (
        "gameplay/services/virtual_player_core/population_runtime.py",
        "reactivate_retired_virtual_player_with_capacity",
    ): 1,
    ("gameplay/services/virtual_player_core/population_runtime.py", "reactivate_virtual_player_profile"): 1,
    ("gameplay/services/virtual_player_core/profile_store.py", "enroll_profile_v2"): 1,
    ("gameplay/services/virtual_player_core/profile_store.py", "lock_maintained_profile_with_scheduled_cycle"): 1,
}


class _SelectForUpdateRelatedVisitor(ast.NodeVisitor):
    def __init__(self, rel_path: str) -> None:
        self.rel_path = rel_path
        self._scope_stack: list[str] = []
        self.hits: set[tuple[str, str, int]] = set()

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self._scope_stack.append(node.name)
        self.generic_visit(node)
        self._scope_stack.pop()

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self._scope_stack.append(node.name)
        self.generic_visit(node)
        self._scope_stack.pop()

    def visit_Call(self, node: ast.Call) -> None:
        chain: list[tuple[str, ast.Call]] = []
        current: ast.AST = node
        while isinstance(current, ast.Call) and isinstance(current.func, ast.Attribute):
            chain.append((current.func.attr, current))
            current = current.func.value

        names = {name for name, _ in chain}
        if "select_for_update" in names and "select_related" in names:
            scope_name = ".".join(self._scope_stack) or "<module>"
            for name, call in chain:
                if name == "select_for_update" and not any(kw.arg == "of" for kw in call.keywords):
                    self.hits.add((self.rel_path, scope_name, call.lineno))

        self.generic_visit(node)


def _scan_unguarded_select_for_update_with_select_related() -> dict[tuple[str, str], int]:
    counts: dict[tuple[str, str], int] = {}
    for app_dir in RUNTIME_APP_DIRS:
        base_dir = PROJECT_ROOT / app_dir
        if not base_dir.exists():
            continue
        for py_path in sorted(base_dir.rglob("*.py")):
            if "migrations" in py_path.parts or "tests" in py_path.parts:
                continue
            rel_path = py_path.relative_to(PROJECT_ROOT).as_posix()
            tree = ast.parse(py_path.read_text(encoding="utf-8"), filename=rel_path)
            visitor = _SelectForUpdateRelatedVisitor(rel_path)
            visitor.visit(tree)
            for _, scope_name, _ in visitor.hits:
                key = (rel_path, scope_name)
                counts[key] = counts.get(key, 0) + 1
    return counts


def test_select_for_update_with_select_related_requires_explicit_of():
    observed = _scan_unguarded_select_for_update_with_select_related()

    unexpected = {
        key: count for key, count in observed.items() if count > INTENTIONAL_PARENT_LOCK_ALLOWLIST.get(key, 0)
    }
    stale = {
        key: expected for key, expected in INTENTIONAL_PARENT_LOCK_ALLOWLIST.items() if observed.get(key, 0) < expected
    }

    assert unexpected == {}, (
        "Found select_for_update() chained with select_related() without of=self_lock_targets(): " f"{unexpected}"
    )
    assert stale == {}, "INTENTIONAL_PARENT_LOCK_ALLOWLIST contains stale entries that should be removed: " f"{stale}"
