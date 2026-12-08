"""P0~P2 架构优化专项回归测试：稀有度单一真源、物品分目录加载、仓库存量白名单拆分。"""

from __future__ import annotations

from pathlib import Path

import core.config as core_config
from core.config import RARITY_ORDER, RARITY_RANK
from core.game_data.item_catalog import (
    load_item_templates_by_key,
    load_item_templates_payload,
    resolve_item_fragment_paths,
)
from core.utils.yaml_validators.jail_persuasion import RARITIES as JAIL_RARITIES
from core.utils.yaml_validators.production import VALID_GROWTH_RARITIES, VALID_SKILL_RARITIES
from core.utils.yaml_validators.rules import validate_warehouse_production
from core.utils.yaml_validators.templates import VALID_GUEST_RARITIES, VALID_ITEM_RARITIES
from core.utils.yaml_validators.virtual_players import _RARITY_RANKS as VP_VALIDATOR_RARITY_RANKS
from gameplay.item_categories import ITEM_RARITY_RANK
from gameplay.services.virtual_player_core.bootstrap_assets import RARITY_ORDER as BOOTSTRAP_RARITY_ORDER
from gameplay.services.virtual_player_core.virtual_assets import VIRTUAL_RARITY_ORDER, VIRTUAL_RARITY_RANK
from guests.growth_rules import RARITY_KEYS as GROWTH_RARITY_KEYS
from guests.rarity import GUEST_RARITY_ORDER
from guilds.services import warehouse_config

DATA = Path(__file__).resolve().parents[1] / "data"


def test_p0_rarity_order_and_rank_use_single_source_of_truth():
    expected = ("black", "gray", "green", "red", "blue", "purple", "orange")
    expected_rank = {rarity: idx for idx, rarity in enumerate(expected)}

    assert RARITY_ORDER == expected
    assert not hasattr(core_config, "RarityConfig")
    assert not hasattr(core_config, "RARITY")
    assert GUEST_RARITY_ORDER == expected
    assert GROWTH_RARITY_KEYS == expected
    assert JAIL_RARITIES == expected
    assert VIRTUAL_RARITY_ORDER == expected
    assert BOOTSTRAP_RARITY_ORDER == expected

    assert RARITY_RANK == expected_rank
    assert ITEM_RARITY_RANK == expected_rank
    assert VIRTUAL_RARITY_RANK == expected_rank
    assert VP_VALIDATOR_RARITY_RANKS == expected_rank

    expected_set = set(expected)
    assert VALID_ITEM_RARITIES == expected_set
    assert VALID_GUEST_RARITIES == expected_set
    assert VALID_SKILL_RARITIES == expected_set
    assert VALID_GROWTH_RARITIES == expected_set


def test_p1a_item_catalog_aggregates_domain_files_and_supports_single_file_override(tmp_path):
    index_path = DATA / "item_templates.yaml"
    payload = load_item_templates_payload(index_path)
    items = payload["items"]
    fragments = resolve_item_fragment_paths(index_path, payload)

    assert len(fragments) == 11
    assert any(path.name == "mission_chests.yaml" for path in fragments)
    assert any(path.name == "skill_books.yaml" for path in fragments)
    assert len(items) == 563
    by_key = load_item_templates_by_key(index_path)
    assert len(by_key) == 563
    assert "mission_chest_v3_wulongshan" in by_key
    assert "book_tangseng_sermon" in by_key

    # 单文件覆盖模式（供 --file 临时配置测试使用）
    custom_file = tmp_path / "custom_items.yaml"
    custom_file.write_text(
        "items:\n  - key: temp_item\n    name: 临时道具\n    effect_type: tool\n",
        encoding="utf-8",
    )
    single_payload = load_item_templates_payload(custom_file)
    assert [row["key"] for row in single_payload["items"]] == ["temp_item"]


def test_p2a_warehouse_production_separates_active_techs_from_legacy_exchange_whitelist():
    warehouse_config.reload_warehouse_production()
    active_production = warehouse_config.get_warehouse_production()
    legacy_whitelist = warehouse_config.get_legacy_exchange_whitelist()

    # 已退役块不再伪装成现役科技产出节点
    for retired_key in ("guard", "resource", "mysticism", "legacy_forging_mechanism_blueprint"):
        assert retired_key not in active_production

    legacy_map = {item.item_key: item.weekly_personal_limit for item in legacy_whitelist}
    assert len(legacy_whitelist) == 14
    assert legacy_map["guild_guard_box_master"] == 1
    assert legacy_map["guild_guard_box_basic"] == 4
    assert legacy_map["resource_pack_silver"] == 0
    assert legacy_map["blueprint_taotieding"] == 3

    # 对外白名单与周限购接口 100% 保留全部存量物品
    all_keys = warehouse_config.get_warehouse_production_item_keys()
    assert set(legacy_map) <= all_keys
    for key, expected_limit in legacy_map.items():
        assert warehouse_config.get_weekly_personal_limit(key) == expected_limit

    # 校验器应拦截非法 legacy_exchange_whitelist 配置
    bad_res = validate_warehouse_production(
        {
            "legacy_exchange_whitelist": [
                {"item_key": "dup_key", "weekly_personal_limit": 2},
                {"item_key": "dup_key", "weekly_personal_limit": 0},
            ]
        }
    )
    assert not bad_res.is_valid
    messages = [str(err) for err in bad_res.errors]
    assert any("duplicate item_key" in msg for msg in messages)
    assert any("weekly_personal_limit" in msg for msg in messages)
