"""潘凤「开山裂甲」与邢道荣「盛气凌人」蓝/紫双阶专属技能及升阶同步测试。"""

from __future__ import annotations

import copy
import random
from importlib import import_module
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from django.apps import apps
from django.db import connection
from django.template.loader import render_to_string

from battle.combatants_pkg.core import Combatant
from battle.combatants_pkg.guest_builder import _serialize_skill, build_guest_combatants
from battle.report_compaction import compact_rounds_for_storage
from battle.simulation.attack_execution import perform_attack
from battle.simulation.battle_flow import simulate_battle
from battle.simulation.damage_calculation import calculate_attack_damage
from battle.status_manager import prepare_combatants_for_round
from battle.support_effects import (
    advance_caster_support_effects_on_turn_start,
    apply_support_incoming_damage,
    get_unit_effective_defense,
    has_active_negative_status,
    is_active_skill_eligible,
    resolve_xing_daorong_damage_multiplier,
    select_highest_defense_enemy_target,
)
from battle.utils.status_effects import apply_status_effect, get_defense_multiplier
from battle.view_helpers import build_rounds_display
from core.exceptions import GuestError
from core.utils.yaml_validators import validate_all_configs, validate_guest_skills
from gameplay.models import InventoryItem, ItemTemplate
from gameplay.services.inventory.guest_items import use_guest_rarity_upgrade_item, use_guest_rebirth_card
from gameplay.services.manor.core import ensure_manor
from guests.models import Guest, GuestRarity, GuestSkill, GuestStatus, GuestTemplate, Skill
from guests.services.skills import forget_guest_skill, is_unforgettable_skill

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "data"
migration_0119 = import_module("guests.migrations.0119_pan_feng_and_xing_daorong_exclusive_skills")


class _FixedRng:
    def __init__(self, value: float = 0.5):
        self.value = value

    def random(self) -> float:
        return self.value

    def uniform(self, a: float, b: float) -> float:
        return (a + b) / 2.0

    def choice(self, seq):
        return seq[0]

    def shuffle(self, seq) -> None:
        return None


def _yaml_skill(key: str, *, trigger_chance: float | None = None) -> dict:
    rows = yaml.safe_load((DATA / "guest_skills.yaml").read_text(encoding="utf-8"))["skills"]
    row = next(item for item in rows if item["key"] == key)
    fake_model = SimpleNamespace(
        key=row["key"],
        name=row["name"],
        base_power=row.get("base_power", 100),
        kind=row.get("kind", "active"),
        status_effect=row.get("status_effect", ""),
        status_probability=row.get("status_probability", 0.0),
        status_duration=row.get("status_duration", 1),
        damage_formula=row.get("damage_formula") or {},
        targets=row.get("targets", 1),
        passive_config=row.get("passive_config") or {},
    )
    payload = _serialize_skill(fake_model)
    if trigger_chance is not None:
        payload["trigger_chance"] = trigger_chance
    return payload


def _make_unit(
    name: str,
    *,
    side: str = "attacker",
    template_key: str = "tpl_unit",
    kind: str = "guest",
    rarity: str = "blue",
    attack: float = 300,
    defense: float = 150,
    unit_defense: float | None = None,
    force: int = 280,
    intellect: int = 210,
    agility: float = 120,
    luck: int = 80,
    hp: int = 30000,
    max_hp: int | None = None,
    skills: list[dict] | None = None,
    guest_id: int | None = 1,
    slot: int = 1,
) -> Combatant:
    full_hp = max_hp if max_hp is not None else hp
    unit = Combatant(
        name=name,
        attack=attack,
        defense=defense,
        hp=hp,
        max_hp=full_hp,
        initial_hp=full_hp,
        side=side,
        rarity=rarity,
        luck=luck,
        agility=agility,
        priority=0,
        kind=kind,
        troop_strength=500 if kind == "troop" else 0,
        skills=copy.deepcopy(skills or []),
        template_key=template_key,
        force_attr=force,
        intellect_attr=intellect,
        defense_attr=int(defense),
        guest_id=guest_id if kind == "guest" else None,
        combatant_slot=slot,
        level=70,
    )
    if kind == "troop":
        unit.unit_defense = float(unit_defense if unit_defense is not None else 25.0)
    return unit


def test_yaml_configs_and_validators_for_pan_feng_and_xing_daorong():
    assert validate_all_configs(DATA).is_valid

    sgyy = yaml.safe_load((DATA / "guests" / "sanguoyanyi.yaml").read_text(encoding="utf-8"))["heroes"]
    by_key = {row["key"]: row for rarity_rows in sgyy.values() for row in rarity_rows}

    assert by_key["hist_sljnbc_0590"]["skills"] == ["pan_feng_kaishan_liejia"]
    assert by_key["hist_sljnbc_0590_blue"]["skills"] == ["pan_feng_kaishan_liejia"]
    assert by_key["hist_sljnbc_0590_purple"]["skills"] == ["pan_feng_kaishan_liejia_purple"]
    assert by_key["hist_sljnbc_0589"]["skills"] == ["xing_daorong_shengqi_lingren"]
    assert by_key["hist_sljnbc_0589_blue"]["skills"] == ["xing_daorong_shengqi_lingren"]
    assert by_key["hist_sljnbc_0589_purple"]["skills"] == ["xing_daorong_shengqi_lingren_purple"]

    skills_by_key = {
        row["key"]: row for row in yaml.safe_load((DATA / "guest_skills.yaml").read_text(encoding="utf-8"))["skills"]
    }
    pf_blue = skills_by_key["pan_feng_kaishan_liejia"]
    pf_purple = skills_by_key["pan_feng_kaishan_liejia_purple"]
    xdr_blue = skills_by_key["xing_daorong_shengqi_lingren"]
    xdr_purple = skills_by_key["xing_daorong_shengqi_lingren_purple"]

    assert pf_blue["rarity"] == "blue" and pf_purple["rarity"] == "purple"
    assert xdr_blue["rarity"] == "blue" and xdr_purple["rarity"] == "purple"
    assert pf_blue["name"] == pf_purple["name"] == "开山裂甲"
    assert xdr_blue["name"] == xdr_purple["name"] == "盛气凌人"
    assert pf_purple["damage_formula"]["base"] > pf_blue["damage_formula"]["base"]
    assert xdr_purple["damage_formula"]["base"] > xdr_blue["damage_formula"]["base"]
    assert pf_purple["passive_config"]["active"]["support_params"]["armor_break_rounds"] == 3
    assert pf_blue["passive_config"]["active"]["support_params"]["armor_break_rounds"] == 2
    assert xdr_purple["passive_config"]["active"]["support_params"]["bully_dmg_bonus"] == pytest.approx(0.3)
    assert xdr_blue["passive_config"]["active"]["support_params"]["bully_dmg_bonus"] == pytest.approx(0.25)

    for key in (
        "pan_feng_kaishan_liejia",
        "pan_feng_kaishan_liejia_purple",
        "xing_daorong_shengqi_lingren",
        "xing_daorong_shengqi_lingren_purple",
    ):
        assert is_unforgettable_skill(key)

    bad_doc = {
        "skills": [
            {
                "key": "bad_pan_feng",
                "name": "错误裂甲",
                "rarity": "blue",
                "kind": "active",
                "passive_config": {
                    "active": {
                        "target_priority": "invalid_priority",
                        "support_effect": "pan_feng_kaishan_liejia",
                        "support_params": {
                            "armor_break_rounds": 0,
                            "self_vuln_bonus": 1.5,
                            "self_vuln_rounds": -1,
                        },
                    }
                },
            },
            {
                "key": "bad_xing",
                "name": "错误盛气",
                "rarity": "blue",
                "kind": "active",
                "passive_config": {
                    "active": {
                        "support_effect": "xing_daorong_shengqi_lingren",
                        "support_params": {
                            "bully_dmg_bonus": 0.0,
                            "timid_dmg_penalty": 1.0,
                        },
                    }
                },
            },
        ]
    }
    validation = validate_guest_skills(bad_doc)
    assert not validation.is_valid
    assert len(validation.errors) >= 6


def test_pan_feng_highest_defense_targeting_armor_break_self_exposure_and_purple_upgrade():
    pf_blue_skill = _yaml_skill("pan_feng_kaishan_liejia", trigger_chance=1.0)
    pf_purple_skill = _yaml_skill("pan_feng_kaishan_liejia_purple", trigger_chance=1.0)

    # 1. 目标锁定：优先敌方当前有效防御最高门客（忽略总防虚高的护院；无存活门客时回退至护院）
    enemy_soft = _make_unit("脆皮谋士", side="defender", defense=140, intellect=400, guest_id=101, slot=1)
    enemy_tank = _make_unit("重甲先锋", side="defender", defense=320, intellect=350, guest_id=102, slot=2)
    enemy_troop = _make_unit(
        "刀盾护院",
        side="defender",
        kind="troop",
        defense=9000,
        unit_defense=30,
        guest_id=None,
        slot=3,
    )
    assert select_highest_defense_enemy_target([enemy_soft, enemy_tank, enemy_troop]) is enemy_tank
    # 重甲先锋破甲后有效防御降至 240，若有另一名 260 防的敌方门客，锁敌会动态转向当前有效防御更高者
    enemy_mid_tank = _make_unit("副坦", side="defender", defense=260, guest_id=103, slot=4)
    apply_status_effect(enemy_tank, "armor_broken", 2, defer=False)
    assert select_highest_defense_enemy_target([enemy_soft, enemy_tank, enemy_mid_tank, enemy_troop]) is enemy_mid_tank
    enemy_soft.hp = 0
    enemy_tank.hp = 0
    enemy_mid_tank.hp = 0
    assert select_highest_defense_enemy_target([enemy_soft, enemy_tank, enemy_mid_tank, enemy_troop]) is enemy_troop

    # 2. 蓝阶实战：锁定最高防门客，即便目标本回合已行动且高智力，仍必定立刻破甲 2 回合；自身收势露怯 +12% 持续 1 回合
    pan_feng = _make_unit(
        "潘凤",
        template_key="hist_sljnbc_0590_blue",
        force=320,
        defense=210,
        agility=130,
        skills=[pf_blue_skill],
        guest_id=10,
    )
    enemy_soft_2 = _make_unit("敌文官", side="defender", defense=150, agility=1, guest_id=201, slot=1)
    enemy_tank_2 = _make_unit("敌重甲", side="defender", defense=360, intellect=500, agility=1, guest_id=202, slot=2)
    enemy_tank_2.has_acted_this_round = True

    prepare_combatants_for_round([pan_feng], [enemy_soft_2, enemy_tank_2], round_no=1)
    enemy_tank_2.has_acted_this_round = True
    ev_blue = perform_attack(pan_feng, [pan_feng], [enemy_soft_2, enemy_tank_2], _FixedRng(0.5))
    assert ev_blue is not None
    assert ev_blue["target"] == "敌重甲"
    assert ev_blue["skills"] == ["开山裂甲"]
    assert enemy_tank_2.status_effects["armor_broken"]["active"] == 2
    assert get_defense_multiplier(enemy_tank_2) == pytest.approx(0.75)
    assert get_unit_effective_defense(enemy_tank_2) == pytest.approx(270.0)
    assert apply_support_incoming_damage(pan_feng, 1000.0) == pytest.approx(1120.0)
    assert has_active_negative_status(pan_feng) is True
    assert ev_blue["support_active_events_before"][0]["effect"] == "开山裂甲"
    assert "破甲 2 回合" in ev_blue["support_active_events_before"][0]["detail_message"]
    assert "受击伤害+12%" in ev_blue["support_active_events_before"][0]["detail_message"]

    # 回合 2 初在潘凤再次行动前，自身露怯仍有效；潘凤行动开始时到期清除
    prepare_combatants_for_round([pan_feng], [enemy_soft_2, enemy_tank_2], round_no=2)
    assert apply_support_incoming_damage(pan_feng, 1000.0) == pytest.approx(1120.0)
    advance_caster_support_effects_on_turn_start(pan_feng, [pan_feng], [enemy_soft_2, enemy_tank_2], round_no=2)
    assert apply_support_incoming_damage(pan_feng, 1000.0) == pytest.approx(1000.0)
    assert has_active_negative_status(pan_feng) is False

    # 3. 紫阶进阶对比：同面板下伤害更高、破甲 3 回合、露怯缓和至 +10%
    pan_feng_purple = _make_unit(
        "紫潘凤",
        template_key="hist_sljnbc_0590_purple",
        rarity="purple",
        force=320,
        defense=210,
        agility=130,
        skills=[pf_purple_skill],
        guest_id=11,
    )
    tank_for_purple = _make_unit("敌重甲紫", side="defender", defense=360, intellect=500, agility=1, guest_id=203)
    prepare_combatants_for_round([pan_feng_purple], [tank_for_purple], round_no=1)
    ev_purple = perform_attack(pan_feng_purple, [pan_feng_purple], [tank_for_purple], _FixedRng(0.5))
    assert ev_purple is not None
    assert ev_purple["damage"] > ev_blue["damage"]
    assert tank_for_purple.status_effects["armor_broken"]["active"] == 3
    assert apply_support_incoming_damage(pan_feng_purple, 1000.0) == pytest.approx(1100.0)

    # 战报压缩与 HTML 渲染兼容
    rounds = [{"round": 1, "lineups": {"attacker": [], "defender": []}, "events": [ev_blue]}]
    compacted = compact_rounds_for_storage(rounds)
    assert compacted[0]["events"][0]["support_active_events_before"][0]["effect"] == "开山裂甲"
    rounds_display = build_rounds_display(rounds, {})
    html = render_to_string(
        "battle/partials/round_event_list.html",
        {
            "events": rounds_display[0]["left_events"],
            "event_list_class": "attacker",
            "round": rounds_display[0],
            "my_side": "attacker",
            "is_spectator": False,
        },
    )
    assert "开山裂甲" in html
    assert "破甲 2 回合" in html


def test_xing_daorong_hybrid_scaling_conditional_damage_and_emergent_synergy_with_pan_feng():
    xdr_blue_skill = _yaml_skill("xing_daorong_shengqi_lingren", trigger_chance=1.0)
    xdr_purple_skill = _yaml_skill("xing_daorong_shengqi_lingren_purple", trigger_chance=1.0)
    pf_blue_skill = _yaml_skill("pan_feng_kaishan_liejia", trigger_chance=1.0)

    # 1. 智武双修校验：提高武力或提高智力均提升技能伤害
    base_xdr = _make_unit("道荣基", force=200, intellect=150, defense=150, skills=[xdr_blue_skill], guest_id=20)
    high_force_xdr = _make_unit("道荣高武", force=380, intellect=150, defense=150, skills=[xdr_blue_skill], guest_id=21)
    high_int_xdr = _make_unit("道荣高智", force=200, intellect=330, defense=150, skills=[xdr_blue_skill], guest_id=22)
    neutral_dummy = _make_unit("同防木桩", side="defender", defense=150, intellect=100, agility=1, guest_id=300)

    d_base = calculate_attack_damage(
        base_xdr, neutral_dummy, [xdr_blue_skill], _FixedRng(0.5), round_priority=0, damage_component="burst"
    ).damage
    d_force = calculate_attack_damage(
        high_force_xdr, neutral_dummy, [xdr_blue_skill], _FixedRng(0.5), round_priority=0, damage_component="burst"
    ).damage
    d_int = calculate_attack_damage(
        high_int_xdr, neutral_dummy, [xdr_blue_skill], _FixedRng(0.5), round_priority=0, damage_component="burst"
    ).damage
    assert d_force > d_base
    assert d_int > d_base

    # 2. 条件倍率精确校验：低防(+25%/+30%)、等防干净(1.0)、高防干净(-15%)、高防带减益(+25%/+30%)
    xdr = _make_unit("邢道荣", defense=180, force=280, intellect=220, skills=[xdr_blue_skill], guest_id=23)
    low_def = _make_unit("低防敌", side="defender", defense=120, guest_id=301)
    eq_def = _make_unit("等防敌", side="defender", defense=180, guest_id=302)
    high_def = _make_unit("高防敌", side="defender", defense=260, guest_id=303)

    assert resolve_xing_daorong_damage_multiplier(xdr, low_def, [xdr_blue_skill]) == pytest.approx(1.25)
    assert resolve_xing_daorong_damage_multiplier(xdr, eq_def, [xdr_blue_skill]) == pytest.approx(1.0)
    assert resolve_xing_daorong_damage_multiplier(xdr, high_def, [xdr_blue_skill]) == pytest.approx(0.85)

    assert resolve_xing_daorong_damage_multiplier(xdr, low_def, [xdr_purple_skill]) == pytest.approx(1.30)
    assert resolve_xing_daorong_damage_multiplier(xdr, high_def, [xdr_purple_skill]) == pytest.approx(0.85)

    # 历史引擎 v14 保持 1.0 且不触发新混合辅助主动技
    assert resolve_xing_daorong_damage_multiplier(
        xdr, low_def, [xdr_blue_skill], battle_engine_version="14"
    ) == pytest.approx(1.0)
    assert not is_active_skill_eligible(xdr, xdr_blue_skill, battle_engine_version="14")

    # 高防目标一旦带有任意减益（如眩晕、破甲，或层数耗尽但仍在集火期的策印），立刻翻转为趁势欺弱增伤
    ceyin_depleted = _make_unit("策印集火敌", side="defender", defense=260, guest_id=304)
    ceyin_depleted.battle_state["_ceyin_mark"] = {"rounds_left": 1, "charges": 0, "weight_mult": 10.0}
    assert has_active_negative_status(ceyin_depleted) is True
    assert resolve_xing_daorong_damage_multiplier(xdr, ceyin_depleted, [xdr_blue_skill]) == pytest.approx(1.25)

    apply_status_effect(high_def, "stunned", 1, defer=False)
    assert resolve_xing_daorong_damage_multiplier(xdr, high_def, [xdr_blue_skill]) == pytest.approx(1.25)
    assert resolve_xing_daorong_damage_multiplier(xdr, high_def, [xdr_purple_skill]) == pytest.approx(1.30)

    # 3. 同一发 2 目标技能中，对两名不同防御的敌人分别判定「遇硬发怵」与「趁势欺弱」
    clean_tank = _make_unit("干净重甲", side="defender", defense=280, agility=1, guest_id=310, slot=1)
    clean_soft = _make_unit("干净脆皮", side="defender", defense=120, agility=1, guest_id=311, slot=2)
    prepare_combatants_for_round([xdr], [clean_tank, clean_soft], round_no=1)
    ev_split = perform_attack(xdr, [xdr], [clean_tank, clean_soft], _FixedRng(0.5))
    assert ev_split is not None
    all_segments = [ev_split, *ev_split.get("additional_targets", [])]
    assert len(all_segments) == 2
    by_target = {seg["target"]: seg for seg in all_segments}
    assert any("遇硬发怵" in ev.get("message", "") for ev in by_target["干净重甲"].get("passive_events_before", []))
    assert any("趁势欺弱" in ev.get("message", "") for ev in by_target["干净脆皮"].get("passive_events_before", []))
    assert by_target["干净脆皮"]["damage"] > by_target["干净重甲"]["damage"]

    # 双目标战报压缩与 HTML 渲染均完整保留两条逐目标提示
    xdr_rounds = [{"round": 1, "lineups": {"attacker": [], "defender": []}, "events": [ev_split]}]
    xdr_compacted = compact_rounds_for_storage(xdr_rounds)
    xdr_display = build_rounds_display(xdr_compacted, {})
    xdr_html = render_to_string(
        "battle/partials/round_event_list.html",
        {
            "events": xdr_display[0]["left_events"],
            "event_list_class": "attacker",
            "round": xdr_display[0],
            "my_side": "attacker",
            "is_spectator": False,
        },
    )
    assert "盛气凌人" in xdr_html
    assert "遇硬发怵" in xdr_html
    assert "趁势欺弱" in xdr_html

    # 4. 无硬编码羁绊的自然协同：潘凤破甲后，同回合邢道荣攻击原本高防的重甲敌人立即由 -15% 翻转为 +30%（紫阶）
    pan_feng = _make_unit(
        "潘凤",
        template_key="hist_sljnbc_0590_blue",
        force=300,
        defense=200,
        agility=150,
        skills=[pf_blue_skill],
        guest_id=30,
        slot=1,
    )
    xdr_purple = _make_unit(
        "紫邢道荣",
        template_key="hist_sljnbc_0589_purple",
        rarity="purple",
        force=300,
        intellect=240,
        defense=180,
        agility=120,
        skills=[xdr_purple_skill],
        guest_id=31,
        slot=2,
    )
    boss_tank_before = _make_unit("重甲敌将", side="defender", defense=260, agility=1, guest_id=401)
    boss_tank_after = _make_unit("重甲敌将", side="defender", defense=260, agility=1, guest_id=402)
    dmg_before_break = calculate_attack_damage(
        xdr_purple, boss_tank_before, [xdr_purple_skill], _FixedRng(0.5), round_priority=0, damage_component="burst"
    ).damage

    prepare_combatants_for_round([pan_feng, xdr_purple], [boss_tank_after], round_no=1)
    perform_attack(pan_feng, [pan_feng, xdr_purple], [boss_tank_after], _FixedRng(0.5))
    assert boss_tank_after.status_effects["armor_broken"]["active"] == 2
    dmg_after_break = calculate_attack_damage(
        xdr_purple, boss_tank_after, [xdr_purple_skill], _FixedRng(0.5), round_priority=0, damage_component="burst"
    ).damage
    assert dmg_after_break > dmg_before_break
    assert dmg_after_break / dmg_before_break > 1.45


@pytest.mark.django_db
def test_migration_0119_unforgettable_and_rarity_upgrade_sync(django_user_model):
    user = django_user_model.objects.create_user(username="pf_xdr_upgrade_user", password="pass123")
    manor = ensure_manor(user)

    pf_green, _ = GuestTemplate.objects.get_or_create(
        key="hist_sljnbc_0590",
        defaults={"name": "潘凤", "archetype": "military", "rarity": GuestRarity.GREEN, "recruitable": False},
    )
    pf_blue, _ = GuestTemplate.objects.get_or_create(
        key="hist_sljnbc_0590_blue",
        defaults={"name": "潘凤", "archetype": "military", "rarity": GuestRarity.BLUE, "recruitable": False},
    )
    pf_purple, _ = GuestTemplate.objects.get_or_create(
        key="hist_sljnbc_0590_purple",
        defaults={"name": "潘凤", "archetype": "military", "rarity": GuestRarity.PURPLE, "recruitable": False},
    )
    xdr_green, _ = GuestTemplate.objects.get_or_create(
        key="hist_sljnbc_0589",
        defaults={"name": "邢道荣", "archetype": "military", "rarity": GuestRarity.GREEN, "recruitable": False},
    )
    xdr_blue, _ = GuestTemplate.objects.get_or_create(
        key="hist_sljnbc_0589_blue",
        defaults={"name": "邢道荣", "archetype": "military", "rarity": GuestRarity.BLUE, "recruitable": False},
    )
    xdr_purple, _ = GuestTemplate.objects.get_or_create(
        key="hist_sljnbc_0589_purple",
        defaults={"name": "邢道荣", "archetype": "military", "rarity": GuestRarity.PURPLE, "recruitable": False},
    )

    book_skill, _ = Skill.objects.get_or_create(
        key="pf_xdr_test_book_skill",
        defaults={"name": "测试兵法", "rarity": GuestRarity.GREEN, "kind": "active"},
    )
    stale_blue_skill, _ = Skill.objects.get_or_create(
        key="pan_feng_kaishan_liejia",
        defaults={"name": "开山裂甲", "rarity": GuestRarity.BLUE, "kind": "active"},
    )

    existing_pf_green = Guest.objects.create(manor=manor, template=pf_green, status=GuestStatus.IDLE)
    GuestSkill.objects.create(guest=existing_pf_green, skill=book_skill, source=GuestSkill.Source.BOOK)

    existing_pf_purple = Guest.objects.create(manor=manor, template=pf_purple, status=GuestStatus.IDLE)
    GuestSkill.objects.create(guest=existing_pf_purple, skill=stale_blue_skill, source=GuestSkill.Source.TEMPLATE)
    GuestSkill.objects.create(guest=existing_pf_purple, skill=book_skill, source=GuestSkill.Source.BOOK)

    existing_xdr_blue = Guest.objects.create(manor=manor, template=xdr_blue, status=GuestStatus.IDLE)

    token_1_tpl, _ = ItemTemplate.objects.update_or_create(
        key="peerless_general_upgrade_token",
        defaults={
            "name": "《上将的自我修养》残卷1",
            "description": "旧说明1",
            "effect_type": ItemTemplate.EffectType.TOOL,
            "is_usable": True,
            "effect_payload": {
                "action": "upgrade_guest_rarity",
                "source_template_keys": ["hist_sljnbc_0589", "hist_sljnbc_0590"],
                "target_template_map": {
                    "hist_sljnbc_0589": "hist_sljnbc_0589_blue",
                    "hist_sljnbc_0590": "hist_sljnbc_0590_blue",
                },
            },
        },
    )
    token_2_tpl, _ = ItemTemplate.objects.update_or_create(
        key="peerless_general_upgrade_token_2",
        defaults={
            "name": "《上将的自我修养》残卷2",
            "description": "旧说明2",
            "effect_type": ItemTemplate.EffectType.TOOL,
            "is_usable": True,
            "effect_payload": {
                "action": "upgrade_guest_rarity",
                "source_template_keys": ["hist_sljnbc_0589_blue", "hist_sljnbc_0590_blue"],
                "target_template_map": {
                    "hist_sljnbc_0589_blue": "hist_sljnbc_0589_purple",
                    "hist_sljnbc_0590_blue": "hist_sljnbc_0590_purple",
                },
            },
        },
    )
    rebirth_tpl, _ = ItemTemplate.objects.update_or_create(
        key="pf_xdr_rebirth_card",
        defaults={
            "name": "门客重生卡",
            "effect_type": ItemTemplate.EffectType.TOOL,
            "is_usable": True,
            "effect_payload": {"action": "rebirth_guest"},
        },
    )

    editor = SimpleNamespace(connection=connection)
    migration_0119.apply_pan_feng_and_xing_daorong_exclusive_skills(apps, editor)
    # 重复执行保持幂等
    migration_0119.apply_pan_feng_and_xing_daorong_exclusive_skills(apps, editor)

    assert list(pf_green.initial_skills.values_list("key", flat=True)) == ["pan_feng_kaishan_liejia"]
    assert list(pf_blue.initial_skills.values_list("key", flat=True)) == ["pan_feng_kaishan_liejia"]
    assert list(pf_purple.initial_skills.values_list("key", flat=True)) == ["pan_feng_kaishan_liejia_purple"]
    assert list(xdr_green.initial_skills.values_list("key", flat=True)) == ["xing_daorong_shengqi_lingren"]
    assert list(xdr_blue.initial_skills.values_list("key", flat=True)) == ["xing_daorong_shengqi_lingren"]
    assert list(xdr_purple.initial_skills.values_list("key", flat=True)) == ["xing_daorong_shengqi_lingren_purple"]

    # 存量绿潘凤保留旧书技并补授蓝阶专属技；存量紫潘凤自动将旧蓝技替换为紫技并保留旧书技
    assert set(existing_pf_green.guest_skills.values_list("skill__key", flat=True)) == {
        "pan_feng_kaishan_liejia",
        "pf_xdr_test_book_skill",
    }
    assert set(existing_pf_purple.guest_skills.values_list("skill__key", flat=True)) == {
        "pan_feng_kaishan_liejia_purple",
        "pf_xdr_test_book_skill",
    }
    assert set(existing_xdr_blue.guest_skills.values_list("skill__key", flat=True)) == {
        "xing_daorong_shengqi_lingren",
    }

    # 升阶残卷文案已同步
    token_1_tpl.refresh_from_db()
    token_2_tpl.refresh_from_db()
    assert "保留专属技能" in token_1_tpl.description
    assert "专属技能同步进阶为紫色品质" in token_2_tpl.description

    # 专属技能不可遗忘
    pf_blue_guest_skill = existing_pf_green.guest_skills.get(skill__key="pan_feng_kaishan_liejia")
    with pytest.raises(GuestError, match="不可遗忘"):
        forget_guest_skill(existing_pf_green, pf_blue_guest_skill.pk)

    # 绿潘凤 -> 蓝潘凤：清空普通技能书，保留蓝色「开山裂甲」
    item_t1 = InventoryItem.objects.create(manor=manor, template=token_1_tpl, quantity=1)
    res_g2b = use_guest_rarity_upgrade_item(manor, item_t1, existing_pf_green.pk)
    existing_pf_green.refresh_from_db()
    assert existing_pf_green.template_id == pf_blue.pk
    assert list(existing_pf_green.guest_skills.values_list("skill__key", flat=True)) == ["pan_feng_kaishan_liejia"]
    assert res_g2b["skills_cleared"] == 1

    # 蓝潘凤 -> 紫潘凤：同步将蓝色「开山裂甲」替换为紫色「开山裂甲」（不留重复技能！）
    GuestSkill.objects.create(guest=existing_pf_green, skill=book_skill, source=GuestSkill.Source.BOOK)
    item_t2_pf = InventoryItem.objects.create(manor=manor, template=token_2_tpl, quantity=1)
    res_b2p_pf = use_guest_rarity_upgrade_item(manor, item_t2_pf, existing_pf_green.pk)
    existing_pf_green.refresh_from_db()
    assert existing_pf_green.template_id == pf_purple.pk
    assert list(existing_pf_green.guest_skills.values_list("skill__key", flat=True)) == [
        "pan_feng_kaishan_liejia_purple"
    ]
    assert res_b2p_pf["skills_cleared"] == 1
    assert "专属技能同步进阶为紫色「开山裂甲」" in res_b2p_pf["_message"]

    # 蓝邢道荣 -> 紫邢道荣：同步进阶为紫色「盛气凌人」
    item_t2_xdr = InventoryItem.objects.create(manor=manor, template=token_2_tpl, quantity=1)
    res_b2p_xdr = use_guest_rarity_upgrade_item(manor, item_t2_xdr, existing_xdr_blue.pk)
    existing_xdr_blue.refresh_from_db()
    assert existing_xdr_blue.template_id == xdr_purple.pk
    assert list(existing_xdr_blue.guest_skills.values_list("skill__key", flat=True)) == [
        "xing_daorong_shengqi_lingren_purple"
    ]
    assert "专属技能同步进阶为紫色「盛气凌人」" in res_b2p_xdr["_message"]

    # 紫阶门客使用重生卡：保留紫色专属技能，清空普通书技
    GuestSkill.objects.create(guest=existing_xdr_blue, skill=book_skill, source=GuestSkill.Source.BOOK)
    rebirth_item = InventoryItem.objects.create(manor=manor, template=rebirth_tpl, quantity=1)
    use_guest_rebirth_card(manor, rebirth_item, existing_xdr_blue.pk)
    existing_xdr_blue.refresh_from_db()
    assert list(existing_xdr_blue.guest_skills.values_list("skill__key", flat=True)) == [
        "xing_daorong_shengqi_lingren_purple"
    ]

    # 真实 ORM 门客构建 Combatant：确认蓝/紫专属技能的 target_priority、support_effect、support_params 完整透传
    combatants = build_guest_combatants([existing_pf_green, existing_xdr_blue], side="attacker")
    by_tpl = {c.template_key: c for c in combatants}
    pf_combat_skill = by_tpl["hist_sljnbc_0590_purple"].skills[0]
    xdr_combat_skill = by_tpl["hist_sljnbc_0589_purple"].skills[0]
    assert pf_combat_skill["key"] == "pan_feng_kaishan_liejia_purple"
    assert pf_combat_skill["target_priority"] == "highest_defense_guest"
    assert pf_combat_skill["support_effect"] == "pan_feng_kaishan_liejia"
    assert pf_combat_skill["support_params"]["armor_break_rounds"] == 3
    assert pf_combat_skill["support_params"]["self_vuln_bonus"] == pytest.approx(0.1)
    assert xdr_combat_skill["key"] == "xing_daorong_shengqi_lingren_purple"
    assert xdr_combat_skill["support_effect"] == "xing_daorong_shengqi_lingren"
    assert xdr_combat_skill["support_params"]["bully_dmg_bonus"] == pytest.approx(0.3)
    assert xdr_combat_skill["support_params"]["timid_dmg_penalty"] == pytest.approx(0.15)


def test_simulate_battle_end_to_end_pan_feng_exposure_cycle_and_xing_daorong_synergy(monkeypatch):
    """完整 simulate_battle 多回合验证：潘凤 R1 露怯覆盖至 R2 自身行动前、R2 行动开始清除，且 R1 破甲立即助攻邢道荣。"""
    monkeypatch.setattr("battle.simulation.damage_calculation.BASE_CRIT_CHANCE", 0.0)
    monkeypatch.setattr("battle.simulation.damage_calculation.DAMAGE_VARIANCE_MIN", 1.0)
    monkeypatch.setattr("battle.simulation.damage_calculation.DAMAGE_VARIANCE_MAX", 1.0)
    monkeypatch.setattr("battle.simulation.attack_execution.calculate_dodge_chance", lambda _unit: 0.0)

    pf_once_skill = _yaml_skill("pan_feng_kaishan_liejia", trigger_chance=1.0)
    pf_once_skill["cooldown_rounds"] = 5
    xdr_skill = _yaml_skill("xing_daorong_shengqi_lingren", trigger_chance=1.0)

    # 行动顺序：高速敌(300) -> 潘凤(200) -> 邢道荣(150) -> 敌重甲(100)
    # R1: 高速敌打潘凤（尚未露怯 1.0x）-> 潘凤破敌重甲并露怯 -> 邢道荣趁势欺弱 -> 敌重甲打潘凤（吃 +12% 露怯）
    # R2: 高速敌在潘凤行动前打潘凤（仍吃 +12% 露怯）-> 潘凤行动开始清除露怯（技能冷却中仅普攻）-> 敌重甲在潘凤行动后打潘凤（恢复 1.0x）
    pf = _make_unit(
        "潘凤",
        side="attacker",
        template_key="hist_sljnbc_0590_blue",
        attack=200,
        force=260,
        defense=180,
        agility=200,
        hp=100000,
        skills=[pf_once_skill],
        guest_id=1,
        slot=1,
    )
    xdr = _make_unit(
        "邢道荣",
        side="attacker",
        template_key="hist_sljnbc_0589_blue",
        attack=200,
        force=260,
        intellect=200,
        defense=160,
        agility=150,
        hp=100000,
        skills=[xdr_skill],
        guest_id=2,
        slot=2,
    )
    xdr.battle_modifiers["target_weight_multiplier"] = 0.0001
    fast_enemy = _make_unit(
        "敌快刀",
        side="defender",
        attack=400,
        force=300,
        defense=120,
        agility=300,
        hp=100000,
        skills=[],
        guest_id=101,
        slot=1,
    )
    slow_tank = _make_unit(
        "敌重甲",
        side="defender",
        attack=400,
        force=300,
        defense=260,
        agility=100,
        hp=100000,
        skills=[],
        guest_id=102,
        slot=2,
    )
    sim = simulate_battle(
        [pf, xdr],
        [fast_enemy, slow_tank],
        _FixedRng(0.5),
        seed=42,
        travel_seconds=0,
        config={"max_rounds": 2},
        battle_engine_version="17",
    )
    assert len(sim.rounds) == 2

    r1_events = sim.rounds[0]["events"]
    r2_events = sim.rounds[1]["events"]

    # R1 邢道荣对原本 260 防（高于自身 160 防）的敌重甲因潘凤破甲触发了「趁势欺弱」
    r1_xdr = next(ev for ev in r1_events if ev.get("actor") == "邢道荣")
    r1_xdr_segments = [r1_xdr, *r1_xdr.get("additional_targets", [])]
    r1_xdr_vs_tank = next(seg for seg in r1_xdr_segments if seg.get("target") == "敌重甲")
    assert any("趁势欺弱" in item.get("message", "") for item in r1_xdr_vs_tank.get("passive_events_before", []))

    # R1 高速敌打潘凤（未露怯 1.0x）vs R2 高速敌打潘凤（潘凤 R2 行动前，露怯仍在 +12%）
    r1_fast = next(ev for ev in r1_events if ev.get("actor") == "敌快刀" and ev.get("target") == "潘凤")
    r2_fast = next(ev for ev in r2_events if ev.get("actor") == "敌快刀" and ev.get("target") == "潘凤")
    assert r2_fast["damage"] == pytest.approx(r1_fast["damage"] * 1.12, abs=2)

    # R1 敌重甲打潘凤（吃 +12% 露怯）vs R2 敌重甲打潘凤（潘凤 R2 行动开始已清除露怯，恢复 1.0x）
    r1_slow = next(ev for ev in r1_events if ev.get("actor") == "敌重甲" and ev.get("target") == "潘凤")
    r2_slow = next(ev for ev in r2_events if ev.get("actor") == "敌重甲" and ev.get("target") == "潘凤")
    assert r1_slow["damage"] == pytest.approx(r2_slow["damage"] * 1.12, abs=2)
    assert r1_fast["damage"] == r2_slow["damage"]

    # 完整 simulate_battle 经压缩与展示链还原后：邢道荣主/副目标提示均以「技能效果」留在各自命中行，不误归为 support_active_events_before
    display = build_rounds_display(compact_rounds_for_storage(sim.rounds), {})
    r1_xdr_display = next(ev for ev in display[0]["left_events"] if ev.get("actor") == "邢道荣")
    assert not r1_xdr_display.get("support_active_events_before")
    assert any(
        item.get("skill_label") == "技能效果" and "趁势欺弱" in item.get("message", "")
        for item in r1_xdr_display.get("passive_events_before", [])
    )
    assert any(
        item.get("skill_label") == "技能效果" and "趁势欺弱" in item.get("message", "")
        for item in r1_xdr_display["additional_targets"][0].get("passive_events_before", [])
    )


def test_pan_feng_armor_break_follows_yan_chixia_guard_and_decays_on_city_wall(monkeypatch):
    """验证燕赤霞替身护卫重定向后破甲挂在燕赤霞身上，且城防墙(skip_turn)上的破甲会按回合正常过期。"""
    from battle.random_context import CURRENT_BATTLE_ENGINE_VERSION

    class _GuardTriggerRng(random.Random):
        def random(self) -> float:
            return 0.0

    pf_skill = _yaml_skill("pan_feng_kaishan_liejia", trigger_chance=1.0)
    pf = _make_unit(
        "潘凤",
        side="attacker",
        template_key="hist_sljnbc_0590_blue",
        attack=200,
        force=260,
        defense=180,
        agility=200,
        hp=50000,
        skills=[pf_skill],
        guest_id=1,
        slot=1,
    )
    ning = _make_unit(
        "宁采臣",
        side="defender",
        template_key="orig_ning_caichen",
        attack=100,
        force=100,
        defense=300,
        agility=100,
        hp=50000,
        guest_id=2,
        slot=1,
    )
    yan = _make_unit(
        "燕赤霞",
        side="defender",
        template_key="orig_yan_chixia",
        attack=150,
        force=150,
        defense=150,
        agility=120,
        hp=50000,
        skills=[{"key": "qn_tiandi", "name": "天地无极", "kind": "passive", "passive_config": {}}],
        guest_id=3,
        slot=2,
    )

    event = perform_attack(
        pf,
        [pf],
        [ning, yan],
        _GuardTriggerRng(),
        battle_engine_version=CURRENT_BATTLE_ENGINE_VERSION,
    )
    assert event is not None
    assert event["target"] == "燕赤霞"
    assert yan.status_effects.get("armor_broken", {}).get("active", 0) > 0
    assert ning.status_effects.get("armor_broken", {}).get("active", 0) == 0

    # 城防墙 skip_turn=True 在 v17 回合末正确扣减破甲持续回合，2 回合后清除
    pf_wall_skill = _yaml_skill("pan_feng_kaishan_liejia", trigger_chance=1.0)
    pf_wall_skill["cooldown_rounds"] = 5
    pf2 = _make_unit(
        "潘凤",
        side="attacker",
        template_key="hist_sljnbc_0590_blue",
        attack=50,
        force=60,
        defense=100,
        agility=200,
        hp=50000,
        skills=[pf_wall_skill],
        guest_id=10,
        slot=1,
    )
    wall = _make_unit(
        "高墙",
        side="defender",
        template_key="wall_lvl10",
        attack=0,
        force=0,
        defense=300,
        agility=0,
        hp=500000,
        guest_id=None,
        slot=1,
    )
    wall.kind = "city_defense"
    wall.battle_modifiers = {"skip_turn": True}
    simulate_battle(
        attacker_units=[pf2],
        defender_units=[wall],
        rng=random.Random(1),
        seed=1,
        travel_seconds=0,
        config={"max_rounds": 2},
        battle_engine_version="17",
    )
    assert wall.status_effects.get("armor_broken", {}).get("active", 0) == 0


def test_ceyin_heji_cooldown_is_v17_only_preserving_v16_replay():
    from battle.support_effects import is_active_skill_eligible, mark_active_skill_cooldown

    actor = _make_unit("军师", side="attacker", template_key="t_strat", guest_id=99, slot=1)
    ceyin_skill = {
        "key": "ceyin_heji",
        "name": "策印合击",
        "kind": "active",
        "support_effect": "ceyin_heji",
        "cooldown_rounds": 2,
    }
    actor.current_round = 1
    mark_active_skill_cooldown(actor, ceyin_skill, battle_engine_version="16")
    actor.current_round = 2
    assert is_active_skill_eligible(actor, ceyin_skill, battle_engine_version="16") is True

    actor.current_round = 1
    mark_active_skill_cooldown(actor, ceyin_skill, battle_engine_version="17")
    actor.current_round = 2
    assert is_active_skill_eligible(actor, ceyin_skill, battle_engine_version="17") is False
    actor.current_round = 4
    assert is_active_skill_eligible(actor, ceyin_skill, battle_engine_version="17") is True
