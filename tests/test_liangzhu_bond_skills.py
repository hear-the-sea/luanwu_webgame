"""梁山伯头像修正及梁祝联动专属技能（「十八相送」「化蝶」）全覆盖测试。"""

from __future__ import annotations

import random
from importlib import import_module
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from django.apps import apps
from django.core.files.storage import default_storage
from django.db import connection, transaction
from django.test import override_settings
from django.urls import reverse

from battle.combatants_pkg.core import Combatant
from battle.random_context import CURRENT_BATTLE_ENGINE_VERSION
from battle.report_compaction import compact_rounds_for_storage, hydrate_event_for_display
from battle.simulation.attack_execution import perform_attack
from battle.simulation.battle_flow import simulate_battle
from battle.support_effects import (
    LIANG_SHANBO_SKILL_KEY,
    LIANG_SHANBO_TEMPLATE_KEY,
    LUCK_HARD_CAP,
    ZHU_YINGTAI_SKILL_KEY,
    ZHU_YINGTAI_TEMPLATE_KEY,
    advance_caster_support_effects_on_turn_start,
    advance_support_effects_for_round,
    apply_support_incoming_damage,
    apply_support_outgoing_damage,
    check_liangzhu_butterfly_triggers,
    consume_butterfly_stacks_for_skill,
    execute_support_active_skill,
    get_effective_luck,
    initialize_liangzhu_battle_effects,
    is_active_skill_eligible,
    resolve_pavilion_escort_damage_share,
)
from battle.utils.status_effects import apply_status_effect
from core.exceptions import GuestError
from core.utils.yaml_validators import validate_all_configs
from gameplay.models import InventoryItem, ItemTemplate
from gameplay.services.inventory.guest_items import use_guest_rebirth_card
from gameplay.services.manor.core import ensure_manor
from guests.models import Guest, GuestRarity, GuestSkill, GuestStatus, GuestTemplate, Skill
from guests.services.skills import (
    forget_guest_skill,
    is_unforgettable_skill,
    learn_guest_skill_from_virtual_book_locked,
)

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "data"
migration_0112 = import_module("guests.migrations.0112_liangzhu_avatar_and_exclusive_skills")


def _load_yaml(relative_path: str) -> dict:
    return yaml.safe_load((DATA / relative_path).read_text(encoding="utf-8"))


def _skill_payload_from_yaml(skill_key: str) -> dict:
    skills = {row["key"]: row for row in _load_yaml("guest_skills.yaml")["skills"]}
    row = dict(skills[skill_key])
    if row.get("kind", "active") == "active":
        row["trigger_chance"] = 1.0
    return row


def _make_combatant(
    *,
    name: str,
    side: str,
    template_key: str,
    hp: int = 2000,
    max_hp: int = 2000,
    attack: int = 400,
    intellect_attr: int = 300,
    force_attr: int = 200,
    defense: int = 120,
    agility: int = 100,
    luck: int = 120,
    kind: str = "guest",
    skills: list[dict] | None = None,
    guest_id: int | None = None,
    combatant_slot: int = 0,
) -> Combatant:
    return Combatant(
        name=name,
        side=side,
        rarity="purple" if template_key == ZHU_YINGTAI_TEMPLATE_KEY else "blue",
        priority=0,
        kind=kind,
        troop_strength=0,
        attack=attack,
        defense=defense,
        hp=hp,
        max_hp=max_hp,
        agility=agility,
        luck=luck,
        force_attr=force_attr,
        intellect_attr=intellect_attr,
        defense_attr=defense,
        skills=list(skills or []),
        guest_id=guest_id,
        template_key=template_key,
        combatant_slot=combatant_slot,
    )


def _flat_attack_skill(
    *, key: str = "test_active_burst", targets: int = 1, base: int = 1000, status_effect: str = ""
) -> dict:
    payload = {
        "key": key,
        "name": "测试爆发技",
        "kind": "active",
        "targets": targets,
        "trigger_chance": 1.0,
        "damage_formula": {"base": base, "ally": {}, "enemy": {}},
    }
    if status_effect:
        payload["status_effect"] = status_effect
        payload["status_probability"] = 1.0
        payload["status_duration"] = 2
    return payload


def test_liangzhu_yaml_contract_and_avatar_asset():
    assert validate_all_configs(DATA).errors == []

    original = _load_yaml("guests/original.yaml")["heroes"]
    liang = next(row for row in original["blue"] if row["key"] == LIANG_SHANBO_TEMPLATE_KEY)
    zhu = next(row for row in original["purple"] if row["key"] == ZHU_YINGTAI_TEMPLATE_KEY)

    assert liang["name"] == "梁山伯"
    assert liang["avatar"] == "40-05_梁山伯.png"
    assert (DATA / "images" / "guests" / liang["avatar"]).is_file()
    assert liang["skills"] == [LIANG_SHANBO_SKILL_KEY]

    assert zhu["name"] == "祝英台"
    assert zhu["skills"] == [ZHU_YINGTAI_SKILL_KEY]

    skills = {row["key"]: row for row in _load_yaml("guest_skills.yaml")["skills"]}
    liang_skill = skills[LIANG_SHANBO_SKILL_KEY]
    assert (liang_skill["name"], liang_skill["rarity"], liang_skill["kind"], liang_skill["targets"]) == (
        "十八相送",
        "blue",
        "active",
        1,
    )
    assert liang_skill["damage_formula"]["ally"]["intellect"] > 0
    assert liang_skill["damage_formula"]["ally"]["defense"] > 0
    assert liang_skill["passive_config"]["active"]["support_effect"] == LIANG_SHANBO_SKILL_KEY
    assert liang_skill["passive_config"]["active"]["support_params"] == {
        "duration_rounds": 2,
        "share_ratio": 0.3,
        "min_protector_hp_ratio": 0.25,
    }

    zhu_skill = skills[ZHU_YINGTAI_SKILL_KEY]
    assert (zhu_skill["name"], zhu_skill["rarity"], zhu_skill["kind"]) == ("化蝶", "purple", "passive")


def test_liang_pavilion_escort_target_selection_duration_and_hp_threshold():
    liang_skill = _skill_payload_from_yaml(LIANG_SHANBO_SKILL_KEY)
    zhu_skill = _skill_payload_from_yaml(ZHU_YINGTAI_SKILL_KEY)

    # 1. 无祝英台时：锁定己方防御最低的存活门客（跳过自身与护院），持续 2 回合
    liang = _make_combatant(
        name="梁山伯",
        side="attacker",
        template_key=LIANG_SHANBO_TEMPLATE_KEY,
        hp=1000,
        max_hp=1000,
        defense=80,
        skills=[liang_skill],
        combatant_slot=1,
    )
    ally_low_def = _make_combatant(
        name="脆皮队友",
        side="attacker",
        template_key="ally_low_def",
        defense=95,
        combatant_slot=2,
    )
    ally_high_def = _make_combatant(
        name="铁卫队友",
        side="attacker",
        template_key="ally_high_def",
        defense=260,
        combatant_slot=3,
    )
    ally_troop = _make_combatant(
        name="刀客",
        side="attacker",
        template_key="dao_ke",
        kind="troop",
        defense=10,
        combatant_slot=4,
    )
    enemy = _make_combatant(name="山贼", side="defender", template_key="enemy_1", combatant_slot=1)

    liang.current_round = 1
    events = execute_support_active_skill(
        liang,
        liang_skill,
        attacker_team=[liang, ally_low_def, ally_high_def, ally_troop],
        defender_team=[enemy],
    )
    assert len(events) == 1
    assert events[0]["target_name"] == "脆皮队友"
    assert events[0]["effect"] == "长亭相护"

    # v17 统一回合规则：第 2 回合梁山伯行动开始扣减 1 回合（剩余 1 回合仍有效）
    advance_support_effects_for_round([liang, ally_low_def, ally_high_def, ally_troop], [enemy], round_no=2)
    advance_caster_support_effects_on_turn_start(
        liang, [liang, ally_low_def, ally_high_def, ally_troop], [enemy], round_no=2
    )
    remaining, share_events, protector, shared = resolve_pavilion_escort_damage_share(
        ally_low_def,
        1000,
        target_team=[liang, ally_low_def, ally_high_def, ally_troop],
    )
    assert remaining == pytest.approx(700.0)
    # 梁山伯常驻 15% 减伤（含分担伤害）：300 * 0.85 = 255
    assert shared == 255
    assert protector is liang
    assert liang.hp == 745
    assert len(share_events) == 1

    # 第 2 回合重放刷新持续回合：第 3 回合梁山伯行动后仍保持生效，第 4 回合梁山伯行动前仍在、行动开始时消散
    liang.current_round = 2
    refresh_events = execute_support_active_skill(
        liang,
        liang_skill,
        attacker_team=[liang, ally_low_def, ally_high_def, ally_troop],
        defender_team=[enemy],
    )
    assert "刷新护持，" in refresh_events[0]["detail_message"]
    advance_support_effects_for_round([liang, ally_low_def, ally_high_def, ally_troop], [enemy], round_no=3)
    advance_caster_support_effects_on_turn_start(
        liang, [liang, ally_low_def, ally_high_def, ally_troop], [enemy], round_no=3
    )
    remaining_r3, _, _, shared_r3 = resolve_pavilion_escort_damage_share(
        ally_low_def,
        100,
        target_team=[liang, ally_low_def, ally_high_def, ally_troop],
    )
    assert remaining_r3 == pytest.approx(70.0)
    # 30 * 0.85 = 25.5 -> 取整 25
    assert shared_r3 == 25
    advance_support_effects_for_round([liang, ally_low_def, ally_high_def, ally_troop], [enemy], round_no=4)
    # 第 4 回合梁山伯行动前：仍处于第 2 轮行动周期内，护持有效
    remaining_r4_before, _, _, shared_r4_before = resolve_pavilion_escort_damage_share(
        ally_low_def,
        100,
        target_team=[liang, ally_low_def, ally_high_def, ally_troop],
    )
    assert remaining_r4_before == pytest.approx(70.0)
    assert shared_r4_before == 25
    # 第 4 回合梁山伯行动开始：2 回合期满消散
    advance_caster_support_effects_on_turn_start(
        liang, [liang, ally_low_def, ally_high_def, ally_troop], [enemy], round_no=4
    )
    remaining_r4, _, _, shared_r4 = resolve_pavilion_escort_damage_share(
        ally_low_def,
        100,
        target_team=[liang, ally_low_def, ally_high_def, ally_troop],
    )
    assert remaining_r4 == 100
    assert shared_r4 == 0

    # 2. 祝英台在队且存活时：即便防御远高于其他队友，仍锁定祝英台
    zhu = _make_combatant(
        name="祝英台",
        side="attacker",
        template_key=ZHU_YINGTAI_TEMPLATE_KEY,
        defense=500,
        skills=[zhu_skill],
        combatant_slot=5,
    )
    liang.hp = 1000
    liang.current_round = 1
    bond_events = execute_support_active_skill(
        liang,
        liang_skill,
        attacker_team=[liang, ally_low_def, zhu],
        defender_team=[enemy],
    )
    assert bond_events[0]["target_name"] == "祝英台"
    assert bond_events[0]["effect"] == "长亭相护"

    # 3. 血量阈值严格边界：hp == 25%（250/1000）与 <25%（249/1000）均不生效；hp == 251/1000 生效
    liang.hp = 250
    rem_exact, ev_exact, prot_exact, sh_exact = resolve_pavilion_escort_damage_share(
        zhu,
        1000,
        target_team=[liang, ally_low_def, zhu],
    )
    assert (rem_exact, ev_exact, prot_exact, sh_exact) == (1000, [], None, 0)
    assert liang.hp == 250

    liang.hp = 249
    rem_below, ev_below, prot_below, sh_below = resolve_pavilion_escort_damage_share(
        zhu,
        1000,
        target_team=[liang, ally_low_def, zhu],
    )
    assert (rem_below, ev_below, prot_below, sh_below) == (1000, [], None, 0)
    assert liang.hp == 249

    liang.hp = 251
    rem_above, ev_above, prot_above, sh_above = resolve_pavilion_escort_damage_share(
        zhu,
        1000,
        target_team=[liang, ally_low_def, zhu],
    )
    assert rem_above == pytest.approx(700.0)
    assert prot_above is liang
    assert sh_above == 251
    assert liang.hp == 0
    assert "力竭阵亡" in ev_above[0]["detail_message"]

    # 4. 祝英台已阵亡时：回退至己方防御最低的存活门客
    liang.hp = 1000
    zhu.hp = 0
    fallback_events = execute_support_active_skill(
        liang,
        liang_skill,
        attacker_team=[liang, ally_low_def, ally_high_def, zhu],
        defender_team=[enemy],
    )
    assert fallback_events[0]["target_name"] == "脆皮队友"
    assert fallback_events[0]["effect"] == "长亭相护"


def test_pavilion_escort_damage_share_preserves_invariants_and_grants_qingqie_stacks():
    liang_skill = _skill_payload_from_yaml(LIANG_SHANBO_SKILL_KEY)
    zhu_skill = _skill_payload_from_yaml(ZHU_YINGTAI_SKILL_KEY)

    liang = _make_combatant(
        name="梁山伯",
        side="defender",
        template_key=LIANG_SHANBO_TEMPLATE_KEY,
        hp=50000,
        max_hp=50000,
        defense=150,
        agility=1,
        skills=[liang_skill],
        combatant_slot=1,
    )
    zhu = _make_combatant(
        name="祝英台",
        side="defender",
        template_key=ZHU_YINGTAI_TEMPLATE_KEY,
        hp=50000,
        max_hp=50000,
        defense=120,
        agility=1,
        skills=[zhu_skill],
        combatant_slot=2,
    )
    attacker = _make_combatant(
        name="敌方刺客",
        side="attacker",
        template_key="enemy_assassin",
        attack=200,
        agility=500,
        luck=1,
        skills=[],
        combatant_slot=1,
    )

    initialize_liangzhu_battle_effects([attacker], [liang, zhu])
    # 将初始 3 层情切先清为 0，验证通过分担伤害逐层积累且最多封顶 3 层
    zhu.battle_state["_zhu_butterfly_stacks"]["stacks"] = 0
    liang.current_round = 1
    execute_support_active_skill(liang, liang_skill, attacker_team=[attacker], defender_team=[liang, zhu])

    # 让敌方单挑祝英台并测试 4 次受击（把梁山伯放在同队供分担，但令敌方必定选中祝英台）
    liang.battle_modifiers["target_weight_multiplier"] = 0.0
    zhu.battle_modifiers["target_weight_multiplier"] = 100.0
    stack_history: list[int] = []
    qingqie_event_counts: list[int] = []
    for hit_no in range(1, 5):
        attacker.current_round = 1
        zhu_hp_before = zhu.hp
        liang_hp_before = liang.hp
        event = perform_attack(attacker, [attacker], [liang, zhu], random.Random(hit_no * 17))
        assert event is not None
        assert event["target"] == "祝英台"
        assert event["is_dodge"] is False
        # 严格校验目标血量变化与战报不变量
        assert event["target_hp_before"] == zhu_hp_before
        assert event["target_hp_after"] == zhu.hp
        assert zhu_hp_before - zhu.hp == event["applied_damage"]
        # 梁山伯确实替祝英台分担了伤害
        assert liang.hp < liang_hp_before
        after = event.get("passive_events_after") or []
        assert any(item.get("effect") == "长亭相护" for item in after)
        qingqie_events = [item for item in after if item.get("effect") == "化蝶·情切"]
        qingqie_event_counts.append(len(qingqie_events))
        stack_history.append(zhu.battle_state["_zhu_butterfly_stacks"]["stacks"])

    assert stack_history == [1, 2, 3, 3]
    assert qingqie_event_counts == [1, 1, 1, 0]


def test_huadie_battle_start_stacks_consume_on_skill_burst_only_and_not_normal_attack():
    zhu_skill = _skill_payload_from_yaml(ZHU_YINGTAI_SKILL_KEY)
    aoe_skill = _flat_attack_skill(key="test_zhu_aoe", targets=2, base=1000)

    def _run_cast(*, initial_stacks: int) -> tuple[dict, int, int, int]:
        zhu = _make_combatant(
            name="祝英台",
            side="attacker",
            template_key=ZHU_YINGTAI_TEMPLATE_KEY,
            attack=400,
            intellect_attr=300,
            agility=500,
            luck=300,
            skills=[zhu_skill, aoe_skill],
            combatant_slot=1,
        )
        e1 = _make_combatant(
            name="木桩甲",
            side="defender",
            template_key="dummy_1",
            hp=10000,
            max_hp=10000,
            defense=100,
            intellect_attr=0,
            agility=1,
            combatant_slot=1,
        )
        e2 = _make_combatant(
            name="木桩乙",
            side="defender",
            template_key="dummy_2",
            hp=10000,
            max_hp=10000,
            defense=100,
            intellect_attr=0,
            agility=1,
            combatant_slot=2,
        )
        start_events = initialize_liangzhu_battle_effects([zhu], [e1, e2])
        assert len(start_events) == 1
        assert start_events[0]["effect"] == "化蝶·情切"
        assert zhu.battle_state["_zhu_butterfly_stacks"]["stacks"] == 3
        zhu.battle_state["_zhu_butterfly_stacks"]["stacks"] = initial_stacks

        event = perform_attack(zhu, [zhu], [e1, e2], random.Random(2026))
        assert event is not None
        assert zhu.battle_state["_zhu_butterfly_stacks"]["stacks"] == 0
        assert "_zhu_butterfly_skill_burst" not in zhu.battle_state
        primary_burst_dmg = int(event["applied_damage"])
        secondary_burst_dmg = int(event["additional_targets"][0]["applied_damage"])
        normal_attack_dmg = int(event["additional_attacks"][0]["applied_damage"])
        return event, primary_burst_dmg, secondary_burst_dmg, normal_attack_dmg

    base_event, base_p1, base_p2, base_normal = _run_cast(initial_stacks=0)
    full_event, full_p1, full_p2, full_normal = _run_cast(initial_stacks=3)
    one_event, one_p1, one_p2, one_normal = _run_cast(initial_stacks=1)

    # 3 层情切：技能段主/副目标全部精准 +24%，普攻段不受污染
    assert full_p1 == int(round(base_p1 * 1.24))
    assert full_p2 == int(round(base_p2 * 1.24))
    assert full_normal == base_normal
    assert any(
        ev.get("effect") == "化蝶·情切" and "耗尽 3 层「情切」" in ev.get("detail_message", "")
        for ev in (full_event.get("passive_events_before") or [])
    )

    # 1 层情切：技能段 +8%，普攻段不变
    assert one_p1 == int(round(base_p1 * 1.08))
    assert one_p2 == int(round(base_p2 * 1.08))
    assert one_normal == base_normal
    assert not any(ev.get("effect") == "化蝶·情切" for ev in (base_event.get("passive_events_before") or []))

    # 纯辅助主动技能（奇正相生）不走技能爆发段，不白白浪费情切层数
    qizheng_skill = _skill_payload_from_yaml("qizheng_xiangsheng")
    zhu_support = _make_combatant(
        name="祝英台",
        side="attacker",
        template_key=ZHU_YINGTAI_TEMPLATE_KEY,
        agility=500,
        skills=[zhu_skill, qizheng_skill],
        combatant_slot=1,
    )
    ally = _make_combatant(name="队友", side="attacker", template_key="ally_1", combatant_slot=2)
    dummy = _make_combatant(name="木桩", side="defender", template_key="dummy", hp=10000, max_hp=10000, agility=1)
    initialize_liangzhu_battle_effects([zhu_support, ally], [dummy])
    zhu_support.current_round = 1
    perform_attack(zhu_support, [zhu_support, ally], [dummy], random.Random(7))
    assert zhu_support.battle_state["_zhu_butterfly_stacks"]["stacks"] == 3


def test_huadie_death_transcendence_when_liang_dies_from_escort_share_cleanses_and_buffs():
    liang_skill = _skill_payload_from_yaml(LIANG_SHANBO_SKILL_KEY)
    zhu_skill = _skill_payload_from_yaml(ZHU_YINGTAI_SKILL_KEY)

    liang = _make_combatant(
        name="梁山伯",
        side="defender",
        template_key=LIANG_SHANBO_TEMPLATE_KEY,
        hp=260,
        max_hp=1000,
        defense=100,
        agility=1,
        skills=[liang_skill],
        combatant_slot=1,
    )
    zhu = _make_combatant(
        name="祝英台",
        side="defender",
        template_key=ZHU_YINGTAI_TEMPLATE_KEY,
        hp=6000,
        max_hp=10000,
        defense=100,
        intellect_attr=0,
        agility=1,
        luck=140,
        skills=[zhu_skill],
        combatant_slot=2,
    )
    stun_skill = _flat_attack_skill(key="enemy_stun_burst", targets=1, base=900, status_effect="stunned")
    enemy = _make_combatant(
        name="马文才护卫",
        side="attacker",
        template_key="enemy_guard",
        attack=150,
        agility=500,
        luck=300,
        skills=[stun_skill],
        combatant_slot=1,
    )

    initialize_liangzhu_battle_effects([enemy], [liang, zhu])
    liang.current_round = 1
    execute_support_active_skill(liang, liang_skill, attacker_team=[enemy], defender_team=[liang, zhu])
    # 预先给祝英台挂破甲 + 士气低落，且敌方技能会再施加眩晕
    apply_status_effect(zhu, "armor_broken", 2, defer=False)
    apply_status_effect(zhu, "weakened", 2, defer=False)
    liang.battle_modifiers["target_weight_multiplier"] = 0.0
    zhu.battle_modifiers["target_weight_multiplier"] = 100.0

    event = perform_attack(enemy, [enemy], [liang, zhu], random.Random(11))
    assert event is not None
    assert liang.hp == 0
    assert zhu.hp > 0

    # 校验「梁祝·化蝶」事件立即触发，且包括本击施加的眩晕在内所有异常状态全部净化
    all_after_events = list(event.get("passive_events_after") or [])
    for sub in event.get("additional_attacks") or []:
        all_after_events.extend(sub.get("passive_events_after") or [])
    butterfly_events = [ev for ev in all_after_events if ev.get("effect") == "梁祝·化蝶"]
    assert len(butterfly_events) == 1
    assert butterfly_events[0]["unit"] == "祝英台"
    assert butterfly_events[0]["healed"] == 3000  # 10000 * 30%
    assert zhu.status_effects == {}

    # 永久光环生效：伤害 +15%（对门客与护院均满额），运势 +30
    guest_dummy = _make_combatant(name="敌门客", side="attacker", template_key="eg", kind="guest")
    troop_dummy = _make_combatant(name="敌护院", side="attacker", template_key="et", kind="troop")
    assert apply_support_outgoing_damage(zhu, guest_dummy, 1000.0) == pytest.approx(1150.0)
    assert apply_support_outgoing_damage(zhu, troop_dummy, 1000.0) == pytest.approx(1150.0)
    assert get_effective_luck(zhu) == pytest.approx(170.0)

    # 运势加成受全局 300 硬上限封顶
    zhu.luck = 290
    assert get_effective_luck(zhu) == pytest.approx(LUCK_HARD_CAP)

    # 整场战斗至多触发一次
    assert check_liangzhu_butterfly_triggers([enemy], [liang, zhu]) == []


def test_huadie_death_transcendence_when_zhu_dies_first_buffs_liang():
    liang_skill = _skill_payload_from_yaml(LIANG_SHANBO_SKILL_KEY)
    zhu_skill = _skill_payload_from_yaml(ZHU_YINGTAI_SKILL_KEY)

    liang = _make_combatant(
        name="梁山伯",
        side="defender",
        template_key=LIANG_SHANBO_TEMPLATE_KEY,
        hp=900,
        max_hp=2000,
        luck=110,
        agility=1,
        skills=[liang_skill],
        combatant_slot=1,
    )
    zhu = _make_combatant(
        name="祝英台",
        side="defender",
        template_key=ZHU_YINGTAI_TEMPLATE_KEY,
        hp=100,
        max_hp=2000,
        agility=1,
        skills=[zhu_skill],
        combatant_slot=2,
    )
    enemy = _make_combatant(
        name="敌方猛将",
        side="attacker",
        template_key="enemy_killer",
        attack=900,
        agility=500,
        luck=1,
        combatant_slot=1,
    )

    initialize_liangzhu_battle_effects([enemy], [liang, zhu])
    apply_status_effect(liang, "stunned", 2, defer=False)
    apply_status_effect(liang, "armor_broken", 2, defer=False)
    liang.battle_modifiers["target_weight_multiplier"] = 0.0
    zhu.battle_modifiers["target_weight_multiplier"] = 100.0

    event = perform_attack(enemy, [enemy], [liang, zhu], random.Random(3))
    assert event is not None
    assert zhu.hp == 0
    assert liang.hp == 1500  # 900 + 2000 * 30%
    assert liang.status_effects == {}
    assert get_effective_luck(liang) == pytest.approx(140.0)
    assert apply_support_outgoing_damage(liang, enemy, 1000.0) == pytest.approx(1150.0)

    butterfly_events = [ev for ev in (event.get("passive_events_after") or []) if ev.get("effect") == "梁祝·化蝶"]
    assert len(butterfly_events) == 1
    assert butterfly_events[0]["unit"] == "梁山伯"
    assert butterfly_events[0]["healed"] == 600


def test_huadie_does_not_trigger_solo_or_simultaneous_death_or_v14_replay():
    liang_skill = _skill_payload_from_yaml(LIANG_SHANBO_SKILL_KEY)
    zhu_skill = _skill_payload_from_yaml(ZHU_YINGTAI_SKILL_KEY)

    # 1. 仅祝英台一人出战（无梁山伯）：有开场 3 层情切，但无死亡契约
    solo_zhu = _make_combatant(
        name="祝英台",
        side="attacker",
        template_key=ZHU_YINGTAI_TEMPLATE_KEY,
        hp=1000,
        max_hp=2000,
        skills=[zhu_skill],
        combatant_slot=1,
    )
    enemy = _make_combatant(name="敌人", side="defender", template_key="e1", combatant_slot=1)
    assert len(initialize_liangzhu_battle_effects([solo_zhu], [enemy])) == 1
    solo_zhu.hp = 0
    assert check_liangzhu_butterfly_triggers([solo_zhu], [enemy]) == []

    # 2. 梁祝同队但同时阵亡（两人 hp == 0）：不触发死亡化蝶
    liang_both = _make_combatant(
        name="梁山伯",
        side="attacker",
        template_key=LIANG_SHANBO_TEMPLATE_KEY,
        hp=1000,
        max_hp=1000,
        skills=[liang_skill],
        combatant_slot=1,
    )
    zhu_both = _make_combatant(
        name="祝英台",
        side="attacker",
        template_key=ZHU_YINGTAI_TEMPLATE_KEY,
        hp=1000,
        max_hp=1000,
        skills=[zhu_skill],
        combatant_slot=2,
    )
    initialize_liangzhu_battle_effects([liang_both, zhu_both], [enemy])
    liang_both.hp = 0
    zhu_both.hp = 0
    assert check_liangzhu_butterfly_triggers([liang_both, zhu_both], [enemy]) == []

    # 3. 历史引擎版本 14 回放隔离（生产版本号为 "14"）：所有梁祝 v15 钩子均保持静默
    liang_v14 = _make_combatant(
        name="梁山伯",
        side="attacker",
        template_key=LIANG_SHANBO_TEMPLATE_KEY,
        hp=1000,
        max_hp=1000,
        skills=[liang_skill],
        combatant_slot=1,
    )
    zhu_v14 = _make_combatant(
        name="祝英台",
        side="attacker",
        template_key=ZHU_YINGTAI_TEMPLATE_KEY,
        hp=1000,
        max_hp=1000,
        skills=[zhu_skill],
        combatant_slot=2,
    )
    assert (
        is_active_skill_eligible(
            liang_v14,
            liang_skill,
            battle_engine_version="14",
            attacker_team=[liang_v14, zhu_v14],
            defender_team=[enemy],
        )
        is False
    )
    assert initialize_liangzhu_battle_effects([liang_v14, zhu_v14], [enemy], battle_engine_version="14") == []
    assert consume_butterfly_stacks_for_skill(zhu_v14, battle_engine_version="14") == []
    rem, evs, prot, sh = resolve_pavilion_escort_damage_share(
        zhu_v14,
        1000,
        target_team=[liang_v14, zhu_v14],
        battle_engine_version="14",
    )
    assert (rem, evs, prot, sh) == (1000, [], None, 0)
    liang_v14.hp = 0
    assert check_liangzhu_butterfly_triggers([liang_v14, zhu_v14], [enemy], battle_engine_version="14") == []

    # 4. 多目标 AOE 同步双杀残血梁祝：不出现因目标遍历顺序引发的抢跑回血救活
    aoe_killer = _make_combatant(
        name="群攻 Boss",
        side="attacker",
        template_key="aoe_boss",
        attack=500,
        agility=500,
        luck=300,
        skills=[_flat_attack_skill(key="aoe_double_kill", targets=2, base=5000)],
        combatant_slot=1,
    )
    liang_low = _make_combatant(
        name="梁山伯",
        side="defender",
        template_key=LIANG_SHANBO_TEMPLATE_KEY,
        hp=500,
        max_hp=2000,
        agility=1,
        skills=[liang_skill],
        combatant_slot=1,
    )
    zhu_low = _make_combatant(
        name="祝英台",
        side="defender",
        template_key=ZHU_YINGTAI_TEMPLATE_KEY,
        hp=500,
        max_hp=2000,
        agility=1,
        skills=[zhu_skill],
        combatant_slot=2,
    )
    initialize_liangzhu_battle_effects([aoe_killer], [liang_low, zhu_low])
    aoe_ev = perform_attack(aoe_killer, [aoe_killer], [liang_low, zhu_low], random.Random(19))
    assert aoe_ev is not None
    assert liang_low.hp == 0 and zhu_low.hp == 0
    all_aoe_after = list(aoe_ev.get("passive_events_after") or [])
    for sub in aoe_ev.get("additional_targets") or []:
        all_aoe_after.extend(sub.get("passive_events_after") or [])
    assert not any(ev.get("effect") == "梁祝·化蝶" for ev in all_aoe_after)


def test_liangzhu_full_simulate_battle_and_report_compaction():
    liang_skill = _skill_payload_from_yaml(LIANG_SHANBO_SKILL_KEY)
    zhu_skill = _skill_payload_from_yaml(ZHU_YINGTAI_SKILL_KEY)
    zhu_active = _flat_attack_skill(key="test_zhu_strike", targets=1, base=1200)

    liang = _make_combatant(
        name="梁山伯",
        side="attacker",
        template_key=LIANG_SHANBO_TEMPLATE_KEY,
        hp=1800,
        max_hp=6000,
        attack=200,
        intellect_attr=320,
        defense=140,
        agility=240,
        luck=300,
        skills=[liang_skill],
        combatant_slot=1,
    )
    zhu = _make_combatant(
        name="祝英台",
        side="attacker",
        template_key=ZHU_YINGTAI_TEMPLATE_KEY,
        hp=8000,
        max_hp=10000,
        attack=220,
        intellect_attr=360,
        defense=120,
        agility=180,
        luck=300,
        skills=[zhu_skill, zhu_active],
        combatant_slot=2,
    )
    boss = _make_combatant(
        name="霸道豪强",
        side="defender",
        template_key="enemy_tyrant",
        hp=40000,
        max_hp=40000,
        attack=650,
        defense=120,
        agility=200,
        luck=100,
        combatant_slot=1,
    )
    liang.battle_modifiers["target_weight_multiplier"] = 0.0
    zhu.battle_modifiers["target_weight_multiplier"] = 100.0

    result = simulate_battle(
        [liang, zhu],
        [boss],
        random.Random(42),
        seed=42,
        travel_seconds=5,
        config={"max_rounds": 8},
        battle_engine_version=CURRENT_BATTLE_ENGINE_VERSION,
    )
    assert result.rounds

    compacted = compact_rounds_for_storage(result.rounds)
    hydrated_effects: set[str] = set()

    def _collect_effects(entry: dict) -> None:
        hydrated = hydrate_event_for_display(entry)
        effect = hydrated.get("effect")
        if effect:
            hydrated_effects.add(str(effect))
        for key in (
            "passive_events_before",
            "passive_events_after",
            "support_active_events_before",
            "additional_targets",
            "additional_attacks",
        ):
            for child in hydrated.get(key) or []:
                if isinstance(child, dict):
                    _collect_effects(child)

    for round_entry in compacted:
        for ev in round_entry.get("events") or []:
            _collect_effects(ev)

    assert "化蝶·情切" in hydrated_effects
    assert "长亭相护" in hydrated_effects
    assert "梁祝·化蝶" in hydrated_effects

    # 验证展示层将受击触发的「长亭相护」「梁祝·化蝶」归并到造成命中的攻击下方，避免串列到对面阵营
    from battle.report_presentation import build_rounds_display

    display_rounds = build_rounds_display(compacted, {}, left_side="attacker")
    attacker_top_effects = {
        ev.get("effect")
        for display_round in display_rounds
        for ev in display_round["left_events"]
        if ev.get("type") == "passive" and ev.get("skill_label") != "主动技能"
    }
    assert "长亭相护" not in attacker_top_effects
    assert "梁祝·化蝶" not in attacker_top_effects
    defender_after_effects = [
        passive
        for display_round in display_rounds
        for ev in display_round["right_events"]
        for passive in (ev.get("passive_events_after") or [])
    ]
    escort_display = next(item for item in defender_after_effects if item.get("effect") == "长亭相护")
    assert escort_display["lost"] > 0
    assert escort_display["skill_label"] == "护持效果"
    assert any(item.get("effect") == "梁祝·化蝶" and item.get("healed", 0) > 0 for item in defender_after_effects)

    # 额外校验：单段攻击后夹杂 hit_taken 被动时「梁祝·化蝶」仍能归并回攻击下方，且主动技「长亭相护」不会被误吞
    from battle.report_events import prepare_passive_display_events

    mixed = prepare_passive_display_events(
        [
            {"order": 1, "type": "attack", "side": "defender", "actor": "敌将", "target": "祝英台"},
            {"order": 2, "type": "passive", "side": "defender", "unit": "敌将", "effect": "狂怒", "message": "狂怒"},
            {"order": 3, "type": "passive", "side": "attacker", "unit": "祝英台", "effect": "梁祝·化蝶", "healed": 500},
            {
                "order": 4,
                "type": "passive",
                "skill_label": "主动技能",
                "side": "attacker",
                "unit": "祝英台",
                "effect": "长亭相护",
                "source_actor": "梁山伯",
            },
        ]
    )
    assert len(mixed) == 3
    assert [row["order"] for row in mixed] == [1, 2, 3]
    assert any(p.get("effect") == "梁祝·化蝶" for p in (mixed[0].get("passive_events_after") or []))
    assert mixed[2]["skill_label"] == "主动技能" and mixed[2]["effect"] == "长亭相护"


@pytest.mark.django_db
def test_liangzhu_unforgettable_and_rebirth_card_protection(django_user_model):
    user = django_user_model.objects.create_user(username="liangzhu_protect_user", password="pass123")
    manor = ensure_manor(user)

    liang_skill, _ = Skill.objects.update_or_create(
        key=LIANG_SHANBO_SKILL_KEY,
        defaults={"name": "十八相送", "rarity": "blue", "kind": "active"},
    )
    zhu_skill, _ = Skill.objects.update_or_create(
        key=ZHU_YINGTAI_SKILL_KEY,
        defaults={"name": "化蝶", "rarity": "purple", "kind": "passive"},
    )
    extra_skills = [
        Skill.objects.create(key=f"lz_test_extra_{i}", name=f"普通技能{i}", rarity="green", kind="active")
        for i in range(1, 5)
    ]

    assert is_unforgettable_skill(liang_skill) is True
    assert is_unforgettable_skill(zhu_skill) is True

    liang_tpl, _ = GuestTemplate.objects.get_or_create(
        key=LIANG_SHANBO_TEMPLATE_KEY,
        defaults={"name": "梁山伯", "rarity": GuestRarity.BLUE, "archetype": "civil"},
    )
    zhu_tpl, _ = GuestTemplate.objects.get_or_create(
        key=ZHU_YINGTAI_TEMPLATE_KEY,
        defaults={"name": "祝英台", "rarity": GuestRarity.PURPLE, "archetype": "civil"},
    )

    liang = Guest.objects.create(
        manor=manor,
        template=liang_tpl,
        level=20,
        force=100,
        intellect=140,
        defense_stat=120,
        agility=100,
        status=GuestStatus.IDLE,
    )
    zhu = Guest.objects.create(
        manor=manor,
        template=zhu_tpl,
        level=20,
        force=100,
        intellect=160,
        defense_stat=120,
        agility=100,
        status=GuestStatus.IDLE,
    )
    liang_gs = GuestSkill.objects.create(guest=liang, skill=liang_skill, source=GuestSkill.Source.TEMPLATE)
    GuestSkill.objects.create(guest=liang, skill=extra_skills[0], source=GuestSkill.Source.BOOK)

    zhu_gs = GuestSkill.objects.create(guest=zhu, skill=zhu_skill, source=GuestSkill.Source.TEMPLATE)
    GuestSkill.objects.create(guest=zhu, skill=extra_skills[0], source=GuestSkill.Source.BOOK)
    GuestSkill.objects.create(guest=zhu, skill=extra_skills[1], source=GuestSkill.Source.BOOK)

    # 1. 无法遗忘专属技能
    with pytest.raises(GuestError, match="不可遗忘"):
        forget_guest_skill(liang, liang_gs.pk)
    with pytest.raises(GuestError, match="不可遗忘"):
        forget_guest_skill(zhu, zhu_gs.pk)

    # 2. 虚拟技能书替换拒绝替换专属技能
    virtual_book_tpl = ItemTemplate.objects.create(
        key="lz_virtual_skill_book",
        name="测试技能书",
        effect_type=ItemTemplate.EffectType.SKILL_BOOK,
        effect_payload={"skill_key": extra_skills[2].key},
    )
    with pytest.raises(GuestError, match="不可遗忘或替换"):
        with transaction.atomic():
            locked_zhu = Guest.objects.select_for_update().get(pk=zhu.pk)
            learn_guest_skill_from_virtual_book_locked(
                manor,
                locked_zhu,
                virtual_book_tpl.pk,
                expected_skill_id=extra_skills[2].pk,
                replace_guest_skill_id=zhu_gs.pk,
            )

    # 3. 门客重生卡清空普通技能但完整保留梁祝专属技能
    rebirth_tpl, _ = ItemTemplate.objects.get_or_create(
        key="test_lz_rebirth_card",
        defaults={
            "name": "重生卡",
            "effect_type": ItemTemplate.EffectType.TOOL,
            "effect_payload": {"action": "rebirth_guest"},
        },
    )
    rebirth_item = InventoryItem.objects.create(
        manor=manor,
        template=rebirth_tpl,
        quantity=2,
        storage_location=InventoryItem.StorageLocation.WAREHOUSE,
    )
    use_guest_rebirth_card(manor, rebirth_item, liang.pk)
    rebirth_item.refresh_from_db()
    use_guest_rebirth_card(manor, rebirth_item, zhu.pk)

    assert list(liang.guest_skills.values_list("skill__key", flat=True)) == [LIANG_SHANBO_SKILL_KEY]
    assert list(zhu.guest_skills.values_list("skill__key", flat=True)) == [ZHU_YINGTAI_SKILL_KEY]


@pytest.mark.django_db
def test_migration_0112_idempotent_avatar_skills_and_four_slot_detail_view(client, django_user_model, tmp_path):
    with override_settings(MEDIA_ROOT=str(tmp_path)):
        user = django_user_model.objects.create_user(username="liangzhu_mig_user", password="pass123")
        manor = ensure_manor(user)

        liang_tpl, _ = GuestTemplate.objects.update_or_create(
            key=LIANG_SHANBO_TEMPLATE_KEY,
            defaults={"name": "梁山伯", "rarity": GuestRarity.BLUE, "archetype": "civil", "avatar": ""},
        )
        zhu_tpl, _ = GuestTemplate.objects.update_or_create(
            key=ZHU_YINGTAI_TEMPLATE_KEY,
            defaults={"name": "祝英台", "rarity": GuestRarity.PURPLE, "archetype": "civil"},
        )
        existing_skills = [
            Skill.objects.create(key=f"mig0112_existing_{i}", name=f"存量技能{i}", rarity="blue", kind="active")
            for i in range(1, 4)
        ]

        liang = Guest.objects.create(manor=manor, template=liang_tpl, level=15, status=GuestStatus.IDLE)
        zhu = Guest.objects.create(manor=manor, template=zhu_tpl, level=30, status=GuestStatus.IDLE)
        for skill in existing_skills:
            GuestSkill.objects.create(guest=zhu, skill=skill, source=GuestSkill.Source.BOOK)

        schema_editor = SimpleNamespace(connection=connection)
        migration_0112.apply_liangzhu_avatar_and_exclusive_skills(apps, schema_editor)
        # 第二次执行保持幂等
        migration_0112.apply_liangzhu_avatar_and_exclusive_skills(apps, schema_editor)

        liang_tpl.refresh_from_db()
        zhu_tpl.refresh_from_db()
        assert liang_tpl.avatar.name == "guests/40-05_梁山伯.webp"
        assert default_storage.exists("guests/40-05_梁山伯.webp")
        assert list(liang_tpl.initial_skills.values_list("key", flat=True)) == [LIANG_SHANBO_SKILL_KEY]
        assert list(zhu_tpl.initial_skills.values_list("key", flat=True)) == [ZHU_YINGTAI_SKILL_KEY]

        assert list(liang.guest_skills.values_list("skill__key", flat=True)) == [LIANG_SHANBO_SKILL_KEY]
        assert set(zhu.guest_skills.values_list("skill__key", flat=True)) == {
            "mig0112_existing_1",
            "mig0112_existing_2",
            "mig0112_existing_3",
            ZHU_YINGTAI_SKILL_KEY,
        }

        # 详情页对满槽追加后的 4 技能祝英台完整渲染，且「化蝶」不可遗忘
        client.force_login(user)
        response = client.get(reverse("guests:detail", kwargs={"pk": zhu.pk}))
        assert response.status_code == 200
        html = response.content.decode("utf-8")
        assert "门客技能（4/4）" in html
        assert "技能位 4：" in html
        assert "化蝶" in html
        assert "存量技能1" in html
        assert "存量技能2" in html
        assert "存量技能3" in html
        assert 'disabled title="不可遗忘"' in html


def test_pavilion_escort_shares_deferred_qiang_wang_counter_damage_and_triggers_huadie():
    liang_skill = _skill_payload_from_yaml(LIANG_SHANBO_SKILL_KEY)
    zhu_skill = _skill_payload_from_yaml(ZHU_YINGTAI_SKILL_KEY)

    liang = _make_combatant(
        name="梁山伯",
        side="attacker",
        template_key=LIANG_SHANBO_TEMPLATE_KEY,
        hp=5000,
        max_hp=5000,
        defense=120,
        agility=10,
        skills=[liang_skill],
        guest_id=101,
        combatant_slot=1,
    )
    zhu = _make_combatant(
        name="祝英台",
        side="attacker",
        template_key=ZHU_YINGTAI_TEMPLATE_KEY,
        hp=5000,
        max_hp=5000,
        attack=100,
        defense=80,
        agility=200,
        luck=1,
        skills=[zhu_skill],
        guest_id=102,
        combatant_slot=2,
    )
    qiang_wang = Combatant(
        name="枪王",
        side="defender",
        rarity="purple",
        hp=50000,
        max_hp=50000,
        attack=5000,
        defense=500,
        agility=1,
        luck=1,
        priority=0,
        kind="troop",
        troop_class="qiang",
        troop_strength=500,
        initial_troop_strength=500,
        unit_attack=10,
        unit_defense=1,
        unit_hp=100,
        template_key="qiang_wang",
        tech_effects={"counter_attack_chance": 1.0, "counter_attack_damage": 0.3},
        combatant_slot=1,
    )

    initialize_liangzhu_battle_effects([liang, zhu], [qiang_wang])
    zhu.battle_state["_zhu_butterfly_stacks"]["stacks"] = 0
    liang.current_round = 1
    zhu.current_round = 1
    qiang_wang.current_round = 1
    execute_support_active_skill(liang, liang_skill, attacker_team=[liang, zhu], defender_team=[qiang_wang])

    liang_hp_before = liang.hp
    zhu_hp_before = zhu.hp
    event = perform_attack(zhu, [liang, zhu], [qiang_wang], random.Random(2026))
    assert event is not None
    counters = [row for row in event.get("additional_attacks") or [] if row.get("reaction_type") == "counter"]
    assert len(counters) == 1
    counter = counters[0]
    counter_after = counter.get("passive_events_after") or []
    share_events = [row for row in counter_after if row.get("effect") == "长亭相护"]
    assert len(share_events) == 1
    assert share_events[0]["shared_source_kind"] == "deferred_counter"
    assert share_events[0]["shared_from_side"] == "defender"
    assert share_events[0]["shared_from_kind"] == "troop"
    assert share_events[0]["lost"] == liang_hp_before - liang.hp > 0
    assert zhu_hp_before - zhu.hp == counter["applied_damage"] > 0
    assert any(row.get("effect") == "化蝶·情切" for row in counter_after)
    assert zhu.battle_state["_zhu_butterfly_stacks"]["stacks"] == 1

    # 第二回合让梁山伯压在 >25% 血量线上并被枪王高额反击分摊击杀，祝英台存活，校验立刻触发「梁祝·化蝶」
    liang.hp = 1400
    liang.max_hp = 5000
    zhu.hp = 8000
    zhu.max_hp = 8000
    qiang_wang.unit_attack = 40
    qiang_wang.attack = 20000
    liang.current_round = 2
    zhu.current_round = 2
    qiang_wang.current_round = 2
    event2 = perform_attack(zhu, [liang, zhu], [qiang_wang], random.Random(2027))
    assert event2 is not None
    counters2 = [row for row in event2.get("additional_attacks") or [] if row.get("reaction_type") == "counter"]
    assert len(counters2) == 1
    assert liang.hp == 0
    counter2_after = counters2[0].get("passive_events_after") or []
    assert any(
        row.get("effect") == "长亭相护" and "力竭阵亡" in row.get("detail_message", "") for row in counter2_after
    )
    assert any(row.get("effect") == "梁祝·化蝶" for row in counter2_after)
    assert zhu.hp > 0
    assert "_liangzhu_butterfly_aura" in zhu.battle_state


def test_pavilion_escort_shares_immediate_reflect_and_counter_damage():
    liang_skill = _skill_payload_from_yaml(LIANG_SHANBO_SKILL_KEY)
    zhu_skill = _skill_payload_from_yaml(ZHU_YINGTAI_SKILL_KEY)

    liang = _make_combatant(
        name="梁山伯",
        side="attacker",
        template_key=LIANG_SHANBO_TEMPLATE_KEY,
        hp=20000,
        max_hp=20000,
        defense=120,
        agility=10,
        skills=[liang_skill],
        guest_id=201,
        combatant_slot=1,
    )
    zhu = _make_combatant(
        name="祝英台",
        side="attacker",
        template_key=ZHU_YINGTAI_TEMPLATE_KEY,
        hp=20000,
        max_hp=20000,
        attack=1500,
        defense=80,
        agility=200,
        luck=1,
        skills=[zhu_skill],
        guest_id=202,
        combatant_slot=2,
    )
    thorn_boss = _make_combatant(
        name="反震反击首领",
        side="defender",
        template_key="thorn_boss",
        hp=50000,
        max_hp=50000,
        attack=1200,
        defense=100,
        agility=1,
        skills=[],
        guest_id=203,
        combatant_slot=1,
    )
    thorn_boss.battle_modifiers["reflect_ratio"] = 0.5
    thorn_boss.battle_modifiers["reflect_cap"] = 5000
    thorn_boss.battle_modifiers["reflect_name"] = "反震甲"
    thorn_boss.battle_modifiers["counter_sources"] = {
        "boss_counter": {
            "chance": 1.0,
            "damage_multiplier": 0.6,
            "scale_stat": "attack",
            "use_defense": False,
            "name": "霸枪反击",
        }
    }

    initialize_liangzhu_battle_effects([liang, zhu], [thorn_boss])
    zhu.battle_state["_zhu_butterfly_stacks"]["stacks"] = 0
    liang.current_round = 1
    zhu.current_round = 1
    execute_support_active_skill(liang, liang_skill, attacker_team=[liang, zhu], defender_team=[thorn_boss])

    liang_before = liang.hp
    event = perform_attack(zhu, [liang, zhu], [thorn_boss], random.Random(2028))
    assert event is not None
    after = event.get("passive_events_after") or []
    share_kinds = {row.get("shared_source_kind") for row in after if row.get("effect") == "长亭相护"}
    assert share_kinds == {"reflect", "counter"}
    assert liang_before - liang.hp == sum(row["lost"] for row in after if row.get("effect") == "长亭相护")
    assert zhu.battle_state["_zhu_butterfly_stacks"]["stacks"] == 2


def test_pavilion_escort_shared_damage_counted_in_arena_tiebreak_and_coop():
    from gameplay.services.arena.coop_damage import aggregate_event_damage
    from gameplay.services.arena.match_helpers import _side_combat_metrics

    rounds = [
        {
            "round": 1,
            "events": [
                {
                    "actor": "敌方猛将",
                    "target": "祝英台",
                    "side": "attacker",
                    "kind": "guest",
                    "damage": 700,
                    "applied_damage": 700,
                    "kills": 0,
                    "actor_guest_id": 11,
                    "actor_owner_entry_id": 501,
                    "target_guest_id": 22,
                    "target_template_key": "hero_boss_target",
                    "target_is_boss": True,
                    "target_state": {"kind": "guest"},
                    "passive_events_after": [
                        {
                            "type": "passive",
                            "skill_label": "护持效果",
                            "side": "defender",
                            "unit": "梁山伯",
                            "target_name": "梁山伯",
                            "effect": "长亭相护",
                            "lost": 300,
                            "shared_source_kind": "direct",
                            "shared_from_side": "attacker",
                            "shared_from_guest_id": 11,
                            "shared_from_owner_entry_id": 501,
                            "shared_from_kind": "guest",
                            "source_guest_id": 33,
                            "protected_guest_id": 22,
                            "protected_template_key": "hero_boss_target",
                            "protected_is_boss": True,
                            "unit_state": {"kind": "guest"},
                        }
                    ],
                }
            ],
        }
    ]
    report = SimpleNamespace(rounds=rounds, attacker_troops={}, defender_troops={}, attacker_team=[], defender_team=[])

    # 1. 擂台平局有效伤害统计：700 + 300 = 1000
    atk_damage, atk_kills = _side_combat_metrics(report, "attacker")
    assert (atk_damage, atk_kills) == (1000, 0)

    # 2. 联战伤害统计：entry 501 总伤害与 boss 伤害均为 1000
    coop_rows = aggregate_event_damage(rounds, boss_template_key="hero_boss_target")
    assert coop_rows[501] == {"total_damage": 1000, "boss_damage": 1000, "guard_damage": 0}

    # 3. 真实单段攻击经 _append_attack_event 弹出到顶层 round["events"] 时，双端统计均不得漏计且计入分担致死击杀
    top_level_rounds = [
        {
            "round": 1,
            "events": [
                {
                    "actor": "敌方猛将",
                    "target": "祝英台",
                    "side": "attacker",
                    "kind": "guest",
                    "damage": 700,
                    "applied_damage": 700,
                    "kills": 0,
                    "actor_guest_id": 11,
                    "actor_owner_entry_id": 501,
                    "target_guest_id": 22,
                    "target_template_key": "hero_boss_target",
                    "target_is_boss": True,
                    "target_state": {"kind": "guest"},
                },
                {
                    "type": "passive",
                    "skill_label": "护持效果",
                    "side": "defender",
                    "unit": "梁山伯",
                    "target_name": "梁山伯",
                    "effect": "长亭相护",
                    "lost": 300,
                    "protector_defeated": True,
                    "shared_source_kind": "direct",
                    "shared_from_side": "attacker",
                    "shared_from_guest_id": 11,
                    "shared_from_owner_entry_id": 501,
                    "shared_from_kind": "guest",
                    "source_guest_id": 33,
                    "protected_guest_id": 22,
                    "protected_template_key": "hero_boss_target",
                    "protected_is_boss": True,
                    "unit_state": {"kind": "guest"},
                },
            ],
        }
    ]
    top_report = SimpleNamespace(
        rounds=top_level_rounds, attacker_troops={}, defender_troops={}, attacker_team=[], defender_team=[]
    )
    assert _side_combat_metrics(top_report, "attacker") == (1000, 1)
    assert aggregate_event_damage(top_level_rounds, boss_template_key="hero_boss_target")[501] == {
        "total_damage": 1000,
        "boss_damage": 1000,
        "guard_damage": 0,
    }


def test_liang_shanbo_permanent_dr_direct_shared_and_floor():
    liang_skill = _skill_payload_from_yaml(LIANG_SHANBO_SKILL_KEY)
    liang = _make_combatant(
        name="梁山伯",
        side="attacker",
        template_key=LIANG_SHANBO_TEMPLATE_KEY,
        hp=1000,
        max_hp=1000,
        defense=100,
        skills=[liang_skill],
        combatant_slot=1,
    )
    ally = _make_combatant(
        name="祝英台",
        side="attacker",
        template_key=ZHU_YINGTAI_TEMPLATE_KEY,
        hp=1000,
        max_hp=1000,
        defense=80,
        combatant_slot=2,
    )
    enemy = _make_combatant(name="山贼", side="defender", template_key="enemy_1", combatant_slot=1)

    # 1. 常驻直击 15% 减伤（含 battle_state 非字典兜底），v14 历史回放不受影响
    assert apply_support_incoming_damage(liang, 1000.0, battle_engine_version="17") == pytest.approx(850.0)
    assert apply_support_incoming_damage(liang, 1000.0, battle_engine_version="14") == pytest.approx(1000.0)
    liang_no_state = _make_combatant(
        name="梁山伯",
        side="attacker",
        template_key=LIANG_SHANBO_TEMPLATE_KEY,
        skills=[liang_skill],
        combatant_slot=3,
    )
    liang_no_state.battle_state = None
    assert apply_support_incoming_damage(liang_no_state, 1000.0, battle_engine_version="17") == pytest.approx(850.0)

    # 2. 分担伤害同样享受 15% 减伤，且被护者仍减免完整 30%（1000 -> 700，梁山伯 300*0.85=255）
    liang.current_round = 1
    execute_support_active_skill(liang, liang_skill, attacker_team=[liang, ally], defender_team=[enemy])
    rem, _evs, prot, shared = resolve_pavilion_escort_damage_share(
        ally,
        1000,
        target_team=[liang, ally],
        battle_engine_version="17",
    )
    assert rem == pytest.approx(700.0)
    assert prot is liang
    assert shared == 255
    assert liang.hp == 745

    # 3. 与外部减伤叠加时受非首领门客全局底线 0.45 约束（0.48 * 0.85 = 0.408 -> 0.45）
    liang.hp = 1000
    liang.battle_modifiers = {"incoming_damage_multiplier": 0.48}
    assert apply_support_incoming_damage(
        liang, 1000.0, existing_incoming_multiplier=0.48, battle_engine_version="17"
    ) == pytest.approx(1000.0 * (0.45 / 0.48))
    _rem2, _evs2, _prot2, shared_clamped = resolve_pavilion_escort_damage_share(
        ally,
        1000,
        target_team=[liang, ally],
        battle_engine_version="17",
    )
    assert shared_clamped == int(300.0 * (0.45 / 0.48))

    # 4. 外部减伤已触底 0.45 时不再突破底线（保留全额分担 300）
    liang.hp = 1000
    liang.battle_modifiers = {"incoming_damage_multiplier": 0.45}
    _rem3, _evs3, _prot3, shared_floor = resolve_pavilion_escort_damage_share(
        ally,
        1000,
        target_team=[liang, ally],
        battle_engine_version="17",
    )
    assert shared_floor == 300


@pytest.mark.django_db
def test_migration_0124_syncs_jintong_and_liang_shanbo_descriptions():
    migration_module = import_module("guests.migrations.0124_update_jintong_and_liang_shanbo_skill_descriptions")
    jintong_skill, _ = Skill.objects.update_or_create(
        key="aladdin_jintong_work_silver",
        defaults={"name": "招财进宝", "rarity": "green", "kind": "passive", "description": "旧描述50%"},
    )
    liang_skill, _ = Skill.objects.update_or_create(
        key=LIANG_SHANBO_SKILL_KEY,
        defaults={"name": "十八相送", "rarity": "blue", "kind": "active", "description": "旧描述"},
    )

    schema_editor = SimpleNamespace(connection=connection)
    migration_module.sync_skill_descriptions(apps, schema_editor)

    jintong_skill.refresh_from_db()
    liang_skill.refresh_from_db()
    assert "100%" in jintong_skill.description
    assert "15%" in liang_skill.description
    assert "含分担伤害" in liang_skill.description
