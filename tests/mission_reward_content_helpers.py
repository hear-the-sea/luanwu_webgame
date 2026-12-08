"""内容测试读取任务宝箱的真实物品池与概率预算。"""

from __future__ import annotations

from pathlib import Path

import pytest

from core.game_data.item_catalog import load_item_templates_payload

DATA_DIR = Path(__file__).resolve().parents[1] / "data"


def mission_reward_payload(mission, items=None) -> dict:
    if items is None:
        payload = load_item_templates_payload((DATA_DIR / "item_templates.yaml"))
        items = {row["key"]: row for row in payload["items"]}
    drops = mission["drop_table"] if isinstance(mission, dict) else mission.drop_table
    chest_keys = {key for key in drops if key.startswith("mission_chest_")}
    assert len(chest_keys) == 1
    chest_key = next(iter(chest_keys))
    assert drops[chest_key] == 1
    chest = items[chest_key]
    assert chest["effect_type"] == "loot_box"
    assert chest["is_usable"] is True
    assert chest["effect_payload"]["mission_reward_version"] == 1
    return chest["effect_payload"]


def reward_item_keys(payload: dict) -> set[str]:
    keys = {row["item_key"] for row in payload.get("item_rewards", [])}
    for group in payload.get("random_item_groups", []):
        keys.update(choice["item_key"] for choice in group["choices"])
    keys.update(choice["item_key"] for choice in payload.get("gear_choices", []))
    return keys


def assert_fixed_reward(payload: dict, item_key: str, quantity: int) -> None:
    rewards = [row for row in payload.get("item_rewards", []) if row["item_key"] == item_key]
    assert rewards == [{"item_key": item_key, "min_quantity": quantity, "max_quantity": quantity}]


def assert_guaranteed_reward(
    payload: dict,
    item_key: str,
    *,
    min_quantity: int = 1,
    max_quantity: int | None = None,
) -> dict:
    """校验某必得奖励存在且数量区间合法，不锁死具体平衡上限数值。"""
    rewards = [row for row in payload.get("item_rewards", []) if row["item_key"] == item_key]
    assert len(rewards) == 1, f"expected single guaranteed reward for {item_key}, got {rewards}"
    row = rewards[0]
    assert row["min_quantity"] >= min_quantity
    assert row["max_quantity"] >= row["min_quantity"]
    if max_quantity is not None:
        assert row["max_quantity"] <= max_quantity
    return row


def assert_random_group(payload: dict, chance: float, quantity: int, choices: dict[str, float]) -> None:
    group = assert_random_group_contract(payload, choices, quantity=quantity)
    assert group["chance"] == pytest.approx(chance)


def assert_random_group_contract(
    payload: dict,
    choices: dict[str, float],
    *,
    quantity: int | None = None,
    min_chance: float = 0.0,
    max_chance: float = 1.0,
    check_weights: bool = True,
) -> dict:
    """校验随机掉落池成员集合、相对权重比例与合法概率区间，与具体调优掉率解耦。"""
    groups = [
        group
        for group in payload.get("random_item_groups", [])
        if {choice["item_key"] for choice in group["choices"]} == set(choices)
        and (quantity is None or group["min_quantity"] == group["max_quantity"] == quantity)
    ]
    assert len(groups) == 1, f"expected unique random group matching {sorted(choices)}, found {len(groups)}"
    group = groups[0]
    assert min_chance < group["chance"] <= max_chance, (group.get("label"), group["chance"])
    assert 0 < group["min_quantity"] <= group["max_quantity"]
    if quantity is not None:
        assert group["min_quantity"] == group["max_quantity"] == quantity
    actual = {choice["item_key"]: choice["weight"] for choice in group["choices"]}
    assert all(weight > 0 for weight in actual.values())
    if check_weights:
        actual_total = sum(actual.values())
        expected_total = sum(choices.values())
        assert {key: weight / actual_total for key, weight in actual.items()} == pytest.approx(
            {key: weight / expected_total for key, weight in choices.items()}
        )
    return group
