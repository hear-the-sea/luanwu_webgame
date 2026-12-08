"""第三阶段清理（virtual_players.yaml 专项瘦身与孤立条目清理迁移 0335 / guests 0110）回归测试。"""

from __future__ import annotations

from copy import deepcopy
from importlib import import_module
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from django.apps import apps
from django.db import connection

from core.game_data.item_catalog import load_item_templates_payload
from core.utils.yaml_validators.virtual_players import _policy_checksum, validate_virtual_players
from gameplay.item_categories import QUEST_TOKEN_KEYS
from gameplay.models import InventoryItem, ItemTemplate
from gameplay.services.manor.core import ensure_manor
from gameplay.services.virtual_player_core.config import (
    DEFAULT_VIRTUAL_PLAYER_CONFIG,
    clear_virtual_player_config_cache,
    load_virtual_player_config,
    load_virtual_player_v2_config,
    policy_checksum,
)
from guests.models import Guest, GuestTemplate

DATA = Path(__file__).resolve().parents[1] / "data"
migration_item_0335 = import_module("gameplay.migrations.0335_cleanup_orphan_baimenlou_fate_seal")
migration_guest_0110 = import_module("guests.migrations.0110_cleanup_orphan_barbarian_vanguard")

DEAD_LIFECYCLE_KEYS = frozenset({"empty_hit_stale_threshold", "empty_hit_window_hours", "stale_no_interaction_days"})
DEAD_GROWTH_KEYS = frozenset({"catch_up_ratio", "slowing_ratio_multiplier", "max_building_step", "max_prestige_step"})
DEAD_PROJECTION_KEYS = frozenset(
    {
        "extra_skill_keys",
        "extra_skills_per_guest",
        "high_tier_skill_keys",
        "high_tier_skill_chance",
        "high_tier_skills_per_guest",
        "early_stage_skill_max",
        "early_stage_skill_count",
        "multi_skill_passive_focus_chance",
        "loot_item_template_keys",
        "loot_item_quantity",
        "inventory_items_per_action",
        "inventory_batch_max_per_cycle",
    }
)
DEAD_POLICY2_KEYS = frozenset({"gear_upgrade_threshold", "roster_tiers", "personas"})


def _load_yaml(relative_path: str) -> dict:
    if relative_path == "item_templates.yaml":
        return load_item_templates_payload(DATA / relative_path)
    return yaml.safe_load((DATA / relative_path).read_text(encoding="utf-8"))


def test_virtual_players_yaml_and_defaults_strip_dead_v1_keys_and_validate():
    raw_text = (DATA / "virtual_players.yaml").read_text(encoding="utf-8")
    assert "&virtual_player_policy_v2" not in raw_text
    assert "&virtual_player_growth_profiles_v2" not in raw_text

    raw = yaml.safe_load(raw_text)
    result = validate_virtual_players(raw)
    assert result.is_valid, [str(err) for err in result.errors]

    assert not (set(raw["lifecycle"]) & DEAD_LIFECYCLE_KEYS)
    assert not (set(raw["growth"]) & DEAD_GROWTH_KEYS)
    assert not (set(raw["projection"]) & DEAD_PROJECTION_KEYS)
    assert not (set(raw["bot_development_v2"]["policies"]["2"]) & DEAD_POLICY2_KEYS)

    assert not (set(DEFAULT_VIRTUAL_PLAYER_CONFIG["lifecycle"]) & DEAD_LIFECYCLE_KEYS)
    assert not (set(DEFAULT_VIRTUAL_PLAYER_CONFIG["growth"]) & DEAD_GROWTH_KEYS)
    assert not (set(DEFAULT_VIRTUAL_PLAYER_CONFIG["projection"]) & DEAD_PROJECTION_KEYS)

    clear_virtual_player_config_cache()
    merged = load_virtual_player_config()
    assert not (set(merged["lifecycle"]) & DEAD_LIFECYCLE_KEYS)
    assert not (set(merged["growth"]) & DEAD_GROWTH_KEYS)
    assert not (set(merged["projection"]) & DEAD_PROJECTION_KEYS)

    v2 = load_virtual_player_v2_config()
    assert v2 is not None
    policy2 = v2.policy(2)
    assert policy2.version == 2
    assert policy_checksum(policy2.payload) == policy2.checksum


def test_virtual_players_validator_keeps_backward_compatibility_for_legacy_policy_fields():
    raw = _load_yaml("virtual_players.yaml")
    legacy_raw = deepcopy(raw)
    policy2 = legacy_raw["bot_development_v2"]["policies"]["2"]
    policy2["gear_upgrade_threshold"] = [0.08, 0.15]
    policy2["roster_tiers"] = {
        "core": [0.85, 1.0],
        "secondary": [0.65, 0.85],
        "bench": [0.35, 0.65],
    }
    policy2["personas"] = {k: {} for k in ("balanced", "rich", "dojo", "guard", "abandoned")}
    policy2["checksum"] = _policy_checksum(policy2)

    valid_res = validate_virtual_players(legacy_raw)
    assert valid_res.is_valid, [str(err) for err in valid_res.errors]

    # 若显式传入非法旧字段值仍应被校验器拦截
    bad_raw = deepcopy(legacy_raw)
    bad_raw["bot_development_v2"]["policies"]["2"]["gear_upgrade_threshold"] = [0.0, 0.2]
    bad_raw["bot_development_v2"]["policies"]["2"]["checksum"] = _policy_checksum(
        bad_raw["bot_development_v2"]["policies"]["2"]
    )
    bad_res = validate_virtual_players(bad_raw)
    assert not bad_res.is_valid
    assert any("gear_upgrade_threshold" in str(err) for err in bad_res.errors)


def test_orphan_entries_removed_while_live_inventory_items_preserved():
    special = _load_yaml("guests/special.yaml")
    assert "red" not in (special.get("heroes") or {})
    special_keys = {hero["key"] for heroes in (special.get("heroes") or {}).values() for hero in (heroes or [])}
    assert "task_barbarian_vanguard" not in special_keys

    items = {entry["key"]: entry for entry in _load_yaml("item_templates.yaml")["items"]}
    assert "baimenlou_fate_seal" not in items
    assert "baimenlou_fate_seal" not in QUEST_TOKEN_KEYS
    # 线上存在玩家库存与集市挂单的历史道具必须保留
    assert "iron_essence" in items
    assert "junior_guest_card" in items


@pytest.mark.django_db
def test_migration_0335_cleans_orphan_baimenlou_fate_seal_safely_and_reverts(django_user_model):
    schema = SimpleNamespace(connection=connection)
    user = django_user_model.objects.create_user(username="phase3_orphan_item_guard", password="pw")
    manor = ensure_manor(user)

    # 场景 1：存在玩家库存时绝不误删
    tpl, _ = ItemTemplate.objects.update_or_create(
        key="baimenlou_fate_seal",
        defaults=migration_item_0335.RESTORE_DEFAULTS,
    )
    inv = InventoryItem.objects.create(manor=manor, template=tpl, quantity=1)
    migration_item_0335.cleanup_orphan_baimenlou_fate_seal(apps, schema)
    assert ItemTemplate.objects.filter(key="baimenlou_fate_seal").exists()

    # 场景 2：无引用时安全删除且幂等
    inv.delete()
    for _ in range(2):
        migration_item_0335.cleanup_orphan_baimenlou_fate_seal(apps, schema)
    assert not ItemTemplate.objects.filter(key="baimenlou_fate_seal").exists()

    # 场景 3：回滚可恢复模板
    migration_item_0335.restore_orphan_baimenlou_fate_seal(apps, schema)
    assert ItemTemplate.objects.filter(key="baimenlou_fate_seal").exists()


@pytest.mark.django_db
def test_migration_0110_cleans_orphan_barbarian_vanguard_safely_and_reverts(django_user_model):
    schema = SimpleNamespace(connection=connection)
    user = django_user_model.objects.create_user(username="phase3_orphan_guest_guard", password="pw")
    manor = ensure_manor(user)

    # 场景 1：存在门客实例时绝不误删
    tpl, _ = GuestTemplate.objects.update_or_create(
        key="task_barbarian_vanguard",
        defaults=migration_guest_0110.RESTORE_DEFAULTS,
    )
    guest = Guest.objects.create(manor=manor, template=tpl)
    migration_guest_0110.cleanup_orphan_barbarian_vanguard(apps, schema)
    assert GuestTemplate.objects.filter(key="task_barbarian_vanguard").exists()

    # 场景 2：无引用时安全删除且幂等
    guest.delete()
    for _ in range(2):
        migration_guest_0110.cleanup_orphan_barbarian_vanguard(apps, schema)
    assert not GuestTemplate.objects.filter(key="task_barbarian_vanguard").exists()

    # 场景 3：回滚可恢复模板
    migration_guest_0110.restore_orphan_barbarian_vanguard(apps, schema)
    assert GuestTemplate.objects.filter(key="task_barbarian_vanguard").exists()
