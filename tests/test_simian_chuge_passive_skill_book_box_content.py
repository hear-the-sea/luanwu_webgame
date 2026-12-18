from pathlib import Path

import yaml

from core.game_data.item_catalog import load_item_templates_payload
from tests.mission_reward_content_helpers import assert_random_group_contract, mission_reward_payload

DATA_DIR = Path(__file__).resolve().parents[1] / "data"


def _load_yaml(filename: str) -> dict:
    if filename == "item_templates.yaml":
        return load_item_templates_payload(DATA_DIR / filename)
    return yaml.safe_load((DATA_DIR / filename).read_text(encoding="utf-8"))


def _current_passive_skill_book_keys(items: dict[str, dict]) -> set[str]:
    skills: dict[str, dict] = {}
    for filename in ("guest_skills.yaml", "arena_coop_special_skills.yaml"):
        skills.update({row["key"]: row for row in _load_yaml(filename)["skills"]})

    passive_skill_keys = {key for key, skill in skills.items() if skill.get("kind") == "passive"}
    return {
        key
        for key, item in items.items()
        if item.get("effect_type") == "skill_book"
        and (item.get("effect_payload") or {}).get("skill_key") in passive_skill_keys
    }


def test_simian_chuge_drops_passive_skill_book_box_at_configured_rate():
    missions = {row["key"]: row for row in _load_yaml("mission_templates.yaml")["missions"]}

    items = {row["key"]: row for row in _load_yaml("item_templates.yaml")["items"]}
    assert_random_group_contract(
        mission_reward_payload(missions["simian_chuge"], items),
        dict.fromkeys(
            {
                "book_last_chance_revival",
                "book_draw_enemy_blades",
                "book_desperate_beast",
            },
            1,
        ),
        quantity=1,
    )


def test_passive_skill_book_box_contains_every_nonexclusive_passive_skill_book():
    items = {row["key"]: row for row in _load_yaml("item_templates.yaml")["items"]}
    box = items["passive_skill_book_box"]
    choices = box["effect_payload"]["skill_book_choices"]
    choice_keys = {choice["item_key"] for choice in choices}

    assert box["effect_type"] == "loot_box"
    assert box["effect_payload"]["skill_book_chance"] == 1
    # 天地无极为兰若寺限定，不能通过通用被动技能宝箱获取。
    assert "qn_tiandi_book" not in choice_keys
    assert choice_keys | {"qn_tiandi_book"} == _current_passive_skill_book_keys(items)
    assert len(choice_keys) == 8
    assert {choice["weight"] for choice in choices} == {1}
    assert all(items[key]["effect_type"] == "skill_book" for key in choice_keys)


def test_task_skill_book_boxes_reuse_large_work_chest_image():
    items = {row["key"]: row for row in _load_yaml("item_templates.yaml")["items"]}

    assert items["civil_skill_book_box"]["image"] == "large.png"
    assert items["passive_skill_book_box"]["image"] == "large.png"
    assert (DATA_DIR / "images" / "items" / "large.png").is_file()
