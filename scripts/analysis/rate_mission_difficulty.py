#!/usr/bin/env python3
"""在隔离内存数据库中用正式引擎评估个人任务，生成可复核的难度评级。"""

from __future__ import annotations

import argparse
import copy
import hashlib
import json
import math
import multiprocessing
import random
import sys
import time
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass
from fractions import Fraction
from functools import lru_cache
from pathlib import Path
from statistics import mean
from unittest.mock import patch

import yaml

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

ICON_VALUES = (1, 2, 3, 4, 8, 12, 16, 32, 48, 64, 128)
METHODOLOGY = {
    "data_scope": "按当前工作区YAML中的任务、敌将、技能、兵种与科技配置评估；不读取运行中游戏库的旧参数",
    "threshold": 0.7,
    "rating": "在首次达到70%胜率的相邻基准梯度间插值并向上取整为1至128分；最高梯度仍未达标时记128分",
    "icons": "4星=1月亮，4月亮=1太阳，4太阳=1皇冠；允许不同图标混合显示，128分=双皇冠",
    "players": "贴合真实玩家成长：前期以绿/蓝门客为主，中后期逐步过渡到全紫，终局最多3名橙将（17紫3橙），2武1文循环；使用对应阶段可获取的合法技能书（最多3槽）与真实6~7槽装备属性（含气血、幸运、带兵容量）",
    "troops": "遵守各梯度真实带兵容量；一阶→二阶→十阶护院逐级成长；10~11档终局梯度启用五行相克配兵；仅门客任务禁用护院；己方科技独立于敌方科技",
    "defense": "保留攻守侧翻转并计入与梯度科技同级的满血城墙与箭塔，守军按同档常规规模保守估算；正式防守可使用全体闲置门客和库存护院",
    "player_bonuses": "玩家采用基准科技与标准品质模板，不计器械光环、帮会科技与绝世名将专属被动；最高档11档用于衡量常规17紫3橙毕业线，超越该线的终极副本（如昆仑封天坛）需配合绝世橙将、器械与帮会科技攻坚",
    "limitations": "相对难度参考；不承诺特定实际门客、装备或技能搭配必定通关",
}


@dataclass(frozen=True)
class GearBundle:
    """分阶段 6~7 槽真实装备合计属性补正（来源：data/item_templates.yaml 对应阶段装备）。"""

    force: int
    intellect: int
    defense: int
    agility: int
    luck: int
    hp: int
    troop_capacity: int = 0


GEAR_TIERS: dict[str, dict[str, GearBundle]] = {
    "starter_black": {
        "military": GearBundle(force=10, intellect=2, defense=18, agility=12, luck=1, hp=350),
        "civil": GearBundle(force=4, intellect=12, defense=16, agility=10, luck=2, hp=320),
    },
    "green_half": {
        "military": GearBundle(force=22, intellect=6, defense=30, agility=26, luck=5, hp=550, troop_capacity=4),
        "civil": GearBundle(force=8, intellect=20, defense=26, agility=24, luck=8, hp=520, troop_capacity=4),
    },
    "green_full": {
        "military": GearBundle(force=40, intellect=12, defense=50, agility=48, luck=10, hp=850, troop_capacity=8),
        "civil": GearBundle(force=15, intellect=35, defense=45, agility=45, luck=15, hp=820, troop_capacity=8),
    },
    "green_blue_mix": {
        "military": GearBundle(force=62, intellect=18, defense=68, agility=55, luck=14, hp=1150, troop_capacity=10),
        "civil": GearBundle(force=20, intellect=62, defense=60, agility=52, luck=18, hp=1100, troop_capacity=10),
    },
    "blue_full": {
        "military": GearBundle(force=95, intellect=25, defense=88, agility=72, luck=18, hp=1550, troop_capacity=15),
        "civil": GearBundle(force=25, intellect=95, defense=78, agility=68, luck=22, hp=1450, troop_capacity=15),
    },
    "purple_early": {
        "military": GearBundle(force=135, intellect=35, defense=115, agility=85, luck=22, hp=1900, troop_capacity=20),
        "civil": GearBundle(force=30, intellect=135, defense=95, agility=82, luck=28, hp=1750, troop_capacity=20),
    },
    "purple_grad": {
        "military": GearBundle(force=185, intellect=45, defense=130, agility=92, luck=25, hp=2250, troop_capacity=25),
        "civil": GearBundle(force=35, intellect=185, defense=105, agility=95, luck=32, hp=2000, troop_capacity=25),
    },
    "purple_bis": {
        "military": GearBundle(force=240, intellect=50, defense=145, agility=105, luck=30, hp=2550, troop_capacity=30),
        "civil": GearBundle(force=40, intellect=245, defense=115, agility=110, luck=38, hp=2250, troop_capacity=30),
    },
    "orange_half": {
        "military": GearBundle(force=225, intellect=50, defense=145, agility=105, luck=28, hp=2550, troop_capacity=30),
        "civil": GearBundle(force=40, intellect=230, defense=118, agility=112, luck=35, hp=2300, troop_capacity=35),
    },
    "orange_grad": {
        "military": GearBundle(force=265, intellect=65, defense=165, agility=120, luck=36, hp=2900, troop_capacity=40),
        "civil": GearBundle(force=50, intellect=275, defense=138, agility=130, luck=42, hp=2650, troop_capacity=50),
    },
    "orange_bis": {
        "military": GearBundle(force=320, intellect=75, defense=190, agility=135, luck=45, hp=3300, troop_capacity=50),
        "civil": GearBundle(force=60, intellect=340, defense=155, agility=150, luck=52, hp=3000, troop_capacity=70),
    },
}

# 各阶段玩家真实可获取的技能书候选池（主动 1 槽 + 被动最多 2 槽，仍严格校验裸属性门槛）
SKILL_POOLS: dict[str, dict[str, tuple[tuple[str, ...], tuple[str, ...]]]] = {
    "none": {
        "military": (("thunder_control",), ()),
        "civil": (("ice_curse", "endless_chatter"), ()),
    },
    "green": {
        "military": (("thunder_control", "ice_curse"), ("iron_wall_heart",)),
        "civil": (
            ("taiyi_wind", "dragon_break_curse", "ice_curse", "endless_chatter"),
            ("steadfast_planning", "iron_wall_heart"),
        ),
    },
    "blue_early": {
        "military": (
            ("fatal_chain_sword", "red_lotus_dance", "thunder_control"),
            ("iron_wall_heart", "draw_enemy_blades"),
        ),
        "civil": (
            ("flower_rain", "soul_erode", "taiyi_wind", "dragon_break_curse"),
            ("steadfast_planning", "iron_wall_heart"),
        ),
    },
    "blue_full": {
        "military": (
            ("fatal_chain_sword", "red_lotus_dance", "thunder_control"),
            ("last_chance_revival", "iron_wall_heart"),
        ),
        "civil": (
            ("tangseng_sermon", "thunder_nine_heavens", "flower_rain"),
            ("steadfast_planning", "last_chance_revival", "iron_wall_heart"),
        ),
    },
    "purple_early": {
        "military": (
            ("dragon_roar", "meteor_pierce_moon", "fatal_chain_sword"),
            ("desperate_beast", "last_chance_revival", "iron_wall_heart"),
        ),
        "civil": (
            ("five_thunder_descent", "tangseng_sermon", "thunder_nine_heavens"),
            ("comrade_command", "steadfast_planning", "last_chance_revival"),
        ),
    },
    "purple_mid": {
        "military": (
            ("dragon_roar", "meteor_pierce_moon", "hell_instant_formation", "fatal_chain_sword"),
            ("bloodthirsty_fury", "desperate_beast", "last_chance_revival", "iron_wall_heart"),
        ),
        "civil": (
            ("brahma_true_fire", "five_thunder_descent", "thunder_nine_heavens"),
            ("comrade_command", "steadfast_planning", "last_chance_revival"),
        ),
    },
    "purple_end": {
        "military": (
            ("city_felling_strike", "prison_break_blade", "dragon_roar", "meteor_pierce_moon", "fatal_chain_sword"),
            ("bloodthirsty_fury", "desperate_beast", "last_chance_revival", "iron_wall_heart"),
        ),
        "civil": (
            ("brahma_true_fire", "five_thunder_descent", "stratagem_burst", "thunder_nine_heavens"),
            ("comrade_command", "steadfast_planning", "last_chance_revival"),
        ),
    },
}

TROOP_TIERS: dict[int, tuple[str, ...]] = {
    1: ("dao_ke", "qiang_ke", "jian_shi", "archer"),
    2: ("dao_jie", "qiang_hao", "jian_hao", "quan_ba", "divine_archer"),
    3: ("dao_sheng", "qiang_wang", "jian_sheng", "quan_sheng", "arrow_god"),
}

TIER3_TROOP_BY_CLASS: dict[str, str] = {
    "dao": "dao_sheng",
    "jian": "jian_sheng",
    "quan": "quan_sheng",
    "gong": "arrow_god",
    "qiang": "qiang_wang",
}


@dataclass(frozen=True)
class BenchmarkProfileSpec:
    """11 档真实玩家成长模型定义。"""

    count: int
    level: int
    primary_rarity: str
    main_equip_stat: int
    technology: int
    troop_count: int
    troop_tier: int
    skill_pool: str
    roster: tuple[tuple[str, int, str], ...]
    roster_label: str
    gear_label: str
    skill_label: str
    use_counter_troops: bool = False


PROFILE_SPECS: tuple[BenchmarkProfileSpec, ...] = (
    BenchmarkProfileSpec(
        count=3,
        level=10,
        primary_rarity="green",
        main_equip_stat=10,
        technology=0,
        troop_count=0,
        troop_tier=1,
        skill_pool="none",
        roster=(("green", 3, "starter_black"),),
        roster_label="3绿",
        gear_label="白/黑开荒装",
        skill_label="基础白书",
    ),
    BenchmarkProfileSpec(
        count=3,
        level=20,
        primary_rarity="green",
        main_equip_stat=22,
        technology=2,
        troop_count=300,
        troop_tier=1,
        skill_pool="green",
        roster=(("green", 3, "green_half"),),
        roster_label="3绿",
        gear_label="半绿装",
        skill_label="初级绿书",
    ),
    BenchmarkProfileSpec(
        count=5,
        level=30,
        primary_rarity="green",
        main_equip_stat=40,
        technology=3,
        troop_count=600,
        troop_tier=1,
        skill_pool="green",
        roster=(("blue", 1, "green_full"), ("green", 4, "green_full")),
        roster_label="4绿1蓝",
        gear_label="完整绿装",
        skill_label="初级绿书",
    ),
    BenchmarkProfileSpec(
        count=5,
        level=40,
        primary_rarity="green",
        main_equip_stat=62,
        technology=4,
        troop_count=800,
        troop_tier=1,
        skill_pool="blue_early",
        roster=(("blue", 2, "green_blue_mix"), ("green", 3, "green_full")),
        roster_label="3绿2蓝",
        gear_label="绿蓝混穿",
        skill_label="初阶蓝书",
    ),
    BenchmarkProfileSpec(
        count=6,
        level=50,
        primary_rarity="blue",
        main_equip_stat=62,
        technology=5,
        troop_count=1000,
        troop_tier=2,
        skill_pool="blue_early",
        roster=(("blue", 4, "green_blue_mix"), ("green", 2, "green_blue_mix")),
        roster_label="2绿4蓝",
        gear_label="绿蓝混穿",
        skill_label="初阶蓝书",
    ),
    BenchmarkProfileSpec(
        count=8,
        level=58,
        primary_rarity="blue",
        main_equip_stat=95,
        technology=6,
        troop_count=1500,
        troop_tier=2,
        skill_pool="blue_full",
        roster=(("blue", 7, "blue_full"), ("green", 1, "green_blue_mix")),
        roster_label="1绿7蓝",
        gear_label="完整蓝装",
        skill_label="中级蓝书",
    ),
    BenchmarkProfileSpec(
        count=10,
        level=68,
        primary_rarity="blue",
        main_equip_stat=95,
        technology=7,
        troop_count=2100,
        troop_tier=2,
        skill_pool="purple_early",
        roster=(("purple", 4, "blue_full"), ("blue", 6, "blue_full")),
        roster_label="6蓝4紫",
        gear_label="完整蓝装",
        skill_label="初级紫书",
    ),
    BenchmarkProfileSpec(
        count=12,
        level=78,
        primary_rarity="purple",
        main_equip_stat=135,
        technology=8,
        troop_count=3000,
        troop_tier=3,
        skill_pool="purple_early",
        roster=(("purple", 12, "purple_early"),),
        roster_label="12紫",
        gear_label="基础紫装",
        skill_label="初级紫书",
    ),
    BenchmarkProfileSpec(
        count=15,
        level=88,
        primary_rarity="purple",
        main_equip_stat=185,
        technology=9,
        troop_count=3750,
        troop_tier=3,
        skill_pool="purple_mid",
        roster=(("orange", 1, "orange_half"), ("purple", 14, "purple_grad")),
        roster_label="14紫1橙",
        gear_label="毕业紫+半橙",
        skill_label="中阶紫书",
    ),
    BenchmarkProfileSpec(
        count=18,
        level=95,
        primary_rarity="purple",
        main_equip_stat=185,
        technology=10,
        troop_count=4500,
        troop_tier=3,
        skill_pool="purple_end",
        roster=(("orange", 2, "orange_grad"), ("purple", 16, "purple_grad")),
        roster_label="16紫2橙",
        gear_label="毕业紫+常规橙",
        skill_label="终局紫/橙书",
        use_counter_troops=True,
    ),
    BenchmarkProfileSpec(
        count=20,
        level=100,
        primary_rarity="purple",
        main_equip_stat=240,
        technology=10,
        troop_count=5000,
        troop_tier=3,
        skill_pool="purple_end",
        roster=(("orange", 3, "orange_bis"), ("purple", 17, "purple_bis")),
        roster_label="17紫3橙",
        gear_label="顶配紫+精选橙",
        skill_label="终局紫/橙书",
        use_counter_troops=True,
    ),
)

# 兼容既有分析脚本的 6 元组摘要：(人数, 等级, 主品质, 主属性装备补正, 科技等级, 护院数)
PROFILES: tuple[tuple[int, int, str, int, int, int], ...] = tuple(
    (spec.count, spec.level, spec.primary_rarity, spec.main_equip_stat, spec.technology, spec.troop_count)
    for spec in PROFILE_SPECS
)


def describe_difficulty(value):
    if value == 1:
        return "一星"
    if value == 128:
        return "双皇冠"
    parts = []
    for divisor, label in ((64, "个皇冠"), (16, "个太阳"), (4, "个月亮"), (1, "颗星")):
        count, value = divmod(value, divisor)
        if count:
            parts.append(f"{count}{label}")
    return "＋".join(parts)


def calculate_difficulty_score(measurements):
    """以原模拟梯度为锚点插值胜率门槛，保留四进制图标的混合位。"""
    target = Fraction(7, 10)
    for index, cell in enumerate(measurements):
        current_rate = Fraction(cell["wins"], cell["trials"])
        if current_rate < target:
            continue
        if index == 0:
            return 1
        previous = measurements[index - 1]
        previous_rate = Fraction(previous["wins"], previous["trials"])
        lower, upper = ICON_VALUES[index - 1 : index + 1]
        position = (target - previous_rate) / (current_rate - previous_rate)
        return max(1, min(128, math.ceil(lower + position * (upper - lower))))
    return 128


def read_yaml(relative):
    return yaml.safe_load((ROOT / relative).read_text(encoding="utf-8"))


def _resolve_counter_troops(enemy_troops: dict | None) -> tuple[str, ...]:
    """按正式战斗引擎 TROOP_COUNTERS 反推克制敌军阵型的我方十阶主力兵种集合。"""
    if not enemy_troops:
        return ()
    from battle.simulation.constants import TROOP_COUNTERS
    from core.game_data.technology import get_troop_class_for_key

    counter_by_defender = {def_cls: atk_cls for atk_cls, def_cls in TROOP_COUNTERS.items()}
    chosen: list[str] = []
    for troop_key, count in enemy_troops.items():
        if int(count or 0) <= 0:
            continue
        defender_class = get_troop_class_for_key(str(troop_key))
        attacker_class = counter_by_defender.get(defender_class)
        counter_troop = TIER3_TROOP_BY_CLASS.get(attacker_class or "")
        if counter_troop and counter_troop not in chosen:
            chosen.append(counter_troop)
    return tuple(chosen)


def bootstrap(extra_templates=()):
    import django
    from django.conf import settings

    settings.configure(
        BASE_DIR=ROOT,
        USE_TZ=True,
        TIME_ZONE="Asia/Shanghai",
        SECRET_KEY="isolated-mission-difficulty-analysis",
        INSTALLED_APPS=[
            "django.contrib.auth",
            "django.contrib.contenttypes",
            "django.contrib.sessions",
            "accounts",
            "gameplay",
            "guests",
            "battle",
            "trade",
            "guilds",
        ],
        AUTH_USER_MODEL="accounts.User",
        DATABASES={"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}},
        CACHES={"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}},
        MEDIA_URL="/media/",
        STATIC_URL="/static/",
        DEFAULT_AUTO_FIELD="django.db.models.BigAutoField",
    )
    django.setup()
    from django.db import connection

    from battle.combatants_pkg import clear_guest_template_cache
    from battle.models import TroopTemplate
    from guests.management.commands.load_guest_templates import Command
    from guests.models import GuestTemplate, Skill

    assert connection.vendor == "sqlite" and connection.settings_dict["NAME"] == ":memory:"
    with connection.schema_editor() as editor:
        for model in (Skill, GuestTemplate, TroopTemplate):
            editor.create_model(model)
    fields = {field.name for field in Skill._meta.fields}
    for row in read_yaml("data/guest_skills.yaml")["skills"]:
        Skill.objects.create(**{key: value for key, value in row.items() if key in fields})

    missions = read_yaml("data/mission_templates.yaml")["missions"]
    required = {
        entry if isinstance(entry, str) else entry["key"]
        for mission in missions
        for entry in mission.get("enemy_guests", [])
    }
    required.update(extra_templates)
    profiles = read_yaml("data/guest_templates.yaml")["attribute_profiles"]
    command = Command()
    loaded = set()
    for path in sorted((ROOT / "data/guests").glob("*.yaml")):
        for rarity, entries in (yaml.safe_load(path.read_text(encoding="utf-8")) or {}).get("heroes", {}).items():
            for entry in entries:
                if entry["key"] not in required:
                    continue
                archetype = entry.get("archetype", "military")
                built = command._build_template_from_stats(
                    entry, rarity, archetype, entry.get("custom_stats") or profiles[rarity][archetype]
                )
                skills = built.pop("skills")
                built.pop("avatar", None)
                template, _ = GuestTemplate.objects.update_or_create(key=built.pop("key"), defaults=built)
                template.initial_skills.set(Skill.objects.filter(key__in=skills))
                loaded.add(template.key)
    if loaded != required:
        raise AssertionError(f"missing enemy templates: {required - loaded}")
    for rarity in ("green", "blue", "purple", "orange"):
        for archetype in ("military", "civil"):
            built = command._build_template_from_stats(
                {"key": f"difficulty_ref_{rarity}_{archetype}", "name": f"基准{rarity}{archetype}"},
                rarity,
                archetype,
                profiles[rarity][archetype],
            )
            built.pop("skills")
            built.pop("avatar", None)
            GuestTemplate.objects.create(**built)
    clear_guest_template_cache()
    troop_fields = {field.name for field in TroopTemplate._meta.fields}
    for row in read_yaml("data/troop_templates.yaml")["troops"]:
        TroopTemplate.objects.create(**{key: value for key, value in row.items() if key in troop_fields})
    return missions


@lru_cache(maxsize=4096)
def build_player(index, side, guest_only, seed, counter_troops: tuple[str, ...] = (), rescue=False):
    from battle.combatants_pkg import build_guest_combatants, build_named_ai_guests, build_troop_combatants
    from core.game_data.technology import build_uniform_tech_levels
    from guests.models import Skill
    from guests.services.skills import collect_unmet_skill_requirements

    spec = PROFILE_SPECS[index]
    template_keys: list[str] = []
    gear_tier_keys: list[str] = []
    slot = 0
    for rarity, rarity_count, gear_tier_key in spec.roster:
        for _ in range(rarity_count):
            archetype = "civil" if slot % 3 == 2 else "military"
            template_keys.append(f"difficulty_ref_{rarity}_{archetype}")
            gear_tier_keys.append(gear_tier_key)
            slot += 1
    assert len(template_keys) == spec.count
    if rescue:
        template_keys[-1] = "orig_ning_caichen"

    def allocate_points(guest, total_points, *, rng):
        if rescue and guest.template.key == "orig_ning_caichen":
            return {"defense": total_points}
        return {"intellect" if guest.archetype == "civil" else "force": total_points}

    with patch("battle.combatants_pkg.ai_generator.allocate_ai_attribute_points", side_effect=allocate_points):
        guests = build_named_ai_guests(
            template_keys,
            level=spec.level,
            rng=random.Random(seed + 900000),
        )

    skill_pool = SKILL_POOLS[spec.skill_pool]
    for guest, gear_tier_key in zip(guests, gear_tier_keys):
        naked = dict(force=guest.force, intellect=guest.intellect, defense=guest.defense_stat, agility=guest.agility)
        gear = GEAR_TIERS[gear_tier_key][guest.archetype]
        guest.force += gear.force
        guest.intellect += gear.intellect
        guest.defense_stat += gear.defense
        guest.agility += gear.agility
        guest.luck += gear.luck
        guest.hp_bonus = getattr(guest, "hp_bonus", 0) + gear.hp
        guest.troop_capacity_bonus = getattr(guest, "troop_capacity_bonus", 0) + gear.troop_capacity
        guest.current_hp = guest.max_hp

        attack_candidates, passive_candidates = skill_pool[guest.archetype]
        learned: list[str] = []
        for key in attack_candidates:
            if not collect_unmet_skill_requirements(guest, Skill.objects.get(key=key), non_equipment_attributes=naked):
                learned.append(key)
                break
        for key in passive_candidates:
            if len(learned) >= 3:
                break
            if not collect_unmet_skill_requirements(guest, Skill.objects.get(key=key), non_equipment_attributes=naked):
                learned.append(key)
        guest._override_skills = ["qn_haoran", *learned[1:]] if rescue and guest is guests[-1] else learned

    troop_count = 0 if guest_only else spec.troop_count
    total_capacity = sum(guest.troop_capacity for guest in guests)
    assert troop_count <= total_capacity, f"P{index + 1} troops {troop_count} > capacity {total_capacity}"

    loadout: dict[str, int] = {}
    if troop_count > 0:
        troop_keys = counter_troops if (spec.use_counter_troops and counter_troops) else TROOP_TIERS[spec.troop_tier]
        per_type, remainder = divmod(troop_count, len(troop_keys))
        loadout = {key: per_type + (1 if pos < remainder else 0) for pos, key in enumerate(troop_keys)}

    units = build_guest_combatants(guests, side, limit=spec.count)
    units += build_troop_combatants(loadout, side, tech_levels=build_uniform_tech_levels(spec.technology))
    return units


def build_city_defense_benchmark(level, side="defender"):
    """按正式城防公式构造满血基准城墙与箭塔（level=0 时为空）。"""
    if level <= 0:
        return []
    from battle.city_defense import (
        ARROW_TOWER_MAX_ATTACK,
        ARROW_TOWER_MAX_DEFENSE,
        WALL_INTERCEPT_CHANCE,
        WALL_MAX_DEFENSE,
        _scale,
        _tower_targets,
        city_defense_max_hp_for_key,
    )
    from battle.combatants_pkg.core import Combatant
    from core.config import BUILDING_KEYS

    wall_hp = city_defense_max_hp_for_key(BUILDING_KEYS.WALL, level)
    wall_defense = _scale(WALL_MAX_DEFENSE, level)
    tower_hp = city_defense_max_hp_for_key(BUILDING_KEYS.ARROW_TOWER, level)
    tower_attack = _scale(ARROW_TOWER_MAX_ATTACK, level)
    tower_defense = _scale(ARROW_TOWER_MAX_DEFENSE, level)
    return [
        Combatant(
            name="城墙",
            attack=0,
            defense=wall_defense,
            hp=wall_hp,
            max_hp=wall_hp,
            side=side,
            rarity="city_defense",
            luck=0,
            agility=0,
            priority=0,
            kind="city_defense",
            troop_strength=1,
            initial_troop_strength=1,
            initial_hp=wall_hp,
            unit_attack=0,
            unit_defense=wall_defense,
            unit_hp=wall_hp,
            template_key=BUILDING_KEYS.WALL,
            level=level,
            battle_modifiers={
                "skip_turn": True,
                "wall_intercept_chance": WALL_INTERCEPT_CHANCE,
                "recovered_before_battle": 0,
            },
        ),
        Combatant(
            name="箭塔",
            attack=tower_attack,
            defense=tower_defense,
            hp=tower_hp,
            max_hp=tower_hp,
            side=side,
            rarity="city_defense",
            luck=0,
            agility=0,
            priority=0,
            kind="city_defense",
            troop_strength=1,
            initial_troop_strength=1,
            initial_hp=tower_hp,
            unit_attack=tower_attack,
            unit_defense=tower_defense,
            unit_hp=tower_hp,
            template_key=BUILDING_KEYS.ARROW_TOWER,
            level=level,
            battle_modifiers={
                "city_defense_attack_targets": _tower_targets(level),
                "fixed_first": True,
                "recovered_before_battle": 0,
            },
        ),
    ]


def evaluate(mission, index, seed, *, rescue=False):
    from battle.combatants_pkg import (
        assign_agility_based_priorities,
        build_guest_combatants,
        build_named_ai_guests,
        build_troop_combatants,
    )
    from battle.constants import get_battle_config
    from battle.random_context import RNG_STREAM_AI_GROWTH, RNG_STREAM_COMBAT, BattleRandomContext
    from battle.simulation import simulate_battle
    from core.game_data.technology import get_guest_stat_bonuses, resolve_enemy_tech_levels

    context = BattleRandomContext.create(seed)
    is_defense = bool(mission.get("is_defense"))
    guest_only = bool(mission.get("guest_only", False))
    player_side, enemy_side = ("defender", "attacker") if is_defense else ("attacker", "defender")
    counter_troops = (
        _resolve_counter_troops(mission.get("enemy_troops"))
        if (PROFILE_SPECS[index].use_counter_troops and not guest_only)
        else ()
    )
    player = copy.deepcopy(build_player(index, player_side, guest_only, seed, counter_troops, rescue))
    if rescue:
        ning = next(unit for unit in player if unit.template_key == "orig_ning_caichen")
    if is_defense:
        player += build_city_defense_benchmark(PROFILE_SPECS[index].technology, side=player_side)
    technology = mission.get("enemy_technology") or {}
    enemies = build_named_ai_guests(
        mission.get("enemy_guests", []),
        level=technology.get("guest_level", 50),
        rng=context.rng(RNG_STREAM_AI_GROWTH),
    )
    enemy = build_guest_combatants(
        enemies,
        enemy_side,
        limit=len(enemies),
        stat_bonuses=get_guest_stat_bonuses(technology),
        override_skill_keys=technology.get("guest_skills"),
    )
    enemy += build_troop_combatants(
        mission.get("enemy_troops") or {}, enemy_side, tech_levels=resolve_enemy_tech_levels(technology)
    )
    attacker, defender = (enemy, player) if is_defense else (player, enemy)
    assign_agility_based_priorities(attacker, defender)
    result = simulate_battle(
        attacker,
        defender,
        rng=context.rng(RNG_STREAM_COMBAT),
        seed=seed,
        travel_seconds=0,
        config=get_battle_config(mission.get("battle_type") or "task1"),
    )
    return dict(
        win=result.winner == player_side,
        **({"rescued": result.winner == player_side and ning.hp > 0} if rescue else {}),
        rounds=len(result.rounds),
        survivors=sum(unit.hp > 0 for unit in player if unit.kind == "guest"),
    )


def _serialize_profile_specs() -> list[dict]:
    return [
        {
            "profile": index + 1,
            "count": spec.count,
            "level": spec.level,
            "roster": spec.roster_label,
            "gear": spec.gear_label,
            "skills": spec.skill_label,
            "technology": spec.technology,
            "troop_count": spec.troop_count,
            "troop_tier": spec.troop_tier,
            "counter_troops": spec.use_counter_troops,
        }
        for index, spec in enumerate(PROFILE_SPECS)
    ]


def export_ratings(report, report_path, ratings_output):
    if report["seeds"] < 40 or any(len(row["measurements"]) != len(PROFILES) for row in report["rows"]):
        raise ValueError("full difficulty ratings require at least 40 seeds across all 11 profiles")
    expected_keys = {mission["key"] for mission in read_yaml("data/mission_templates.yaml")["missions"]}
    if {row["key"] for row in report["rows"]} != expected_keys:
        raise ValueError("simulation report does not cover the current complete mission catalog")
    if [tuple(profile) for profile in report["profiles"]] != list(PROFILES):
        raise ValueError("simulation report uses different benchmark profiles")
    changed_sources = [
        source
        for source, digest in report["source_sha256"].items()
        if hashlib.sha256((ROOT / source).read_bytes()).hexdigest() != digest
    ]
    if changed_sources:
        raise ValueError(f"simulation sources have changed; rerun the simulation: {changed_sources}")
    report["methodology"] = METHODOLOGY
    report["profile_specs"] = _serialize_profile_specs()
    (ROOT / report_path).write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    ratings = {}
    mission_inputs = report.get("mission_inputs") or {}
    for row in report["rows"]:
        passed = next((cell for cell in row["measurements"] if cell["win_rate"] >= 0.7), None)
        index = passed["profile"] - 1 if passed else len(PROFILES) - 1
        value = calculate_difficulty_score(row["measurements"])
        is_defense = bool((mission_inputs.get(row["key"]) or {}).get("is_defense"))
        summary = (
            "4颗星＝1个月亮，4个月亮＝1个太阳，4个太阳＝1个皇冠。防守评级已计入同档城墙与箭塔，守军按同档常规规模保守估算；正式防守可使用全庄园闲置门客与库存护院。"
            if is_defense
            else "4颗星＝1个月亮，4个月亮＝1个太阳，4个太阳＝1个皇冠。评级来自战斗模拟，阵容与技能搭配会影响实战。"
        )
        ratings[row["key"]] = {
            "value": value,
            "label": describe_difficulty(value),
            "summary": summary,
            "profile": index + 1,
            "win_rate": passed["win_rate"] if passed else row["measurements"][-1]["win_rate"],
            "ceiling_exceeded": passed is None,
        }
    (ROOT / ratings_output).write_text(
        json.dumps(
            {
                "schema_version": 1,
                "simulation_report": report_path,
                "simulation_battles": report["total_battles"],
                "seeds_per_profile": report["seeds"],
                "ratings": ratings,
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    lines = [
        "# 个人任务模拟难度评级",
        "",
        f"共 {len(ratings)} 个任务，11 个真实成长基准梯度，每格 {report['seeds']} 个固定种子，合计 {report['total_battles']:,} 场正式引擎战斗。",
        "",
        "本次依据当前工作区配置文件，包含最新敌将属性、技能、真实兵力及科技；运行中游戏库的旧参数不参与评级。",
        "",
        "评级在首次达到 70% 胜率的相邻基准梯度间插值，并向上取整为 1～128 分。最高梯度仍未达标的任务记为 128 分，并在下表标记。",
        "",
        "图标按四进制累计：4 星＝1 月亮，4 月亮＝1 太阳，4 太阳＝1 皇冠。不同图标可以混合显示，例如 5 分＝1 月亮＋1 星，21 分＝1 太阳＋1 月亮＋1 星，128 分＝双皇冠。",
        "",
        "玩家基准采用贴合实际养成的成长曲线（前期绿/蓝门客为主 → 中后期过渡全紫 → 终局最多 3 名橙将，配真实 6~7 槽装备与对应阶段技能书），采用基准科技、不计器械光环与帮会科技；10～11 档终局梯度启用五行相克配兵。进攻任务不计城防；防守任务额外计入与当前梯度科技同级的满血城墙与箭塔。",
        "",
        "| 梯度 | 人数 | 等级 | 阵容构成 | 装备档位 | 技能书 | 科技 | 护院 | 难度 |",
        "| --- | ---: | ---: | --- | --- | --- | ---: | --- | --- |",
    ]
    for index, spec in enumerate(PROFILE_SPECS):
        troop_desc = (
            "0"
            if spec.troop_count == 0
            else f"{spec.troop_count}（T{spec.troop_tier}{'克制' if spec.use_counter_troops else '混合'}）"
        )
        lines.append(
            f"| {index + 1} | {spec.count} | {spec.level} | {spec.roster_label} | {spec.gear_label} | "
            f"{spec.skill_label} | {spec.technology} | {troop_desc} | {describe_difficulty(ICON_VALUES[index])} |"
        )
    lines += [
        "",
        "仅门客任务的玩家护院数为零。各梯度护院均不超过正式带兵容量，科技按玩家梯度设定，敌方科技按各任务原配置。",
        "",
        "| 任务 | 难度分 | 图标 | 达标或最高梯度胜率 | 备注 |",
        "| --- | ---: | --- | ---: | --- |",
    ]
    for row in report["rows"]:
        rating = ratings[row["key"]]
        note = "最高基准仍未达70%" if rating["ceiling_exceeded"] else ""
        lines.append(f"| {row['name']} | {rating['value']} | {rating['label']} | {rating['win_rate']:.1%} | {note} |")
    report_filename = Path(report_path).name
    markdown_name = report_filename.replace("simulation", "ratings").replace(".json", ".md")
    lines += [
        "",
        f"完整数据：[模拟报告]({report_filename})。",
        "",
        f"复现：`python scripts/analysis/rate_mission_difficulty.py --seeds {report['seeds']} --seed-start {report['seed_start']}`。脚本仅使用独立内存 SQLite，不连接生产数据库。",
        "",
    ]
    (ROOT / "reports" / markdown_name).write_text("\n".join(lines), encoding="utf-8")


def _evaluate_mission_worker(task: tuple[dict, tuple[int, ...], int, int]) -> dict:
    mission, indices, seeds, seed_start = task
    from django.conf import settings

    if not settings.configured:
        bootstrap()
    measurements = []
    for index in indices:
        trials = [evaluate(mission, index, seed_start + offset) for offset in range(seeds)]
        measurements.append(
            dict(
                profile=index + 1,
                trials=seeds,
                wins=sum(row["win"] for row in trials),
                win_rate=mean(row["win"] for row in trials),
                mean_rounds=round(mean(row["rounds"] for row in trials), 2),
                mean_survivors=round(mean(row["survivors"] for row in trials), 2),
            )
        )
    return dict(key=mission["key"], name=mission["name"], measurements=measurements)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seeds", type=int, default=40)
    parser.add_argument("--seed-start", type=int, default=410000)
    parser.add_argument("--pilot", action="store_true")
    parser.add_argument("--mission", action="append")
    parser.add_argument("--workers", type=int, default=1)
    parser.add_argument("--output", default="reports/mission_difficulty_simulation_20261210.json")
    parser.add_argument("--from-report", action="store_true")
    parser.add_argument("--ratings-output", default="data/mission_difficulty_ratings.json")
    args = parser.parse_args()
    if args.from_report:
        report = json.loads((ROOT / args.output).read_text(encoding="utf-8"))
        export_ratings(report, args.output, args.ratings_output)
        return
    missions = bootstrap()
    if args.mission:
        missions = [mission for mission in missions if mission["key"] in args.mission]
    from battle.random_context import CURRENT_BATTLE_ENGINE_VERSION, CURRENT_RNG_VERSION

    started = time.monotonic()
    indices = (0, 5, 10) if args.pilot else tuple(range(len(PROFILES)))
    seeds = 1 if args.pilot else args.seeds
    tasks = [(mission, indices, seeds, args.seed_start) for mission in missions]
    if args.workers > 1 and len(tasks) > 1:
        with ProcessPoolExecutor(max_workers=args.workers, mp_context=multiprocessing.get_context("spawn")) as executor:
            rows = list(executor.map(_evaluate_mission_worker, tasks))
    else:
        rows = [_evaluate_mission_worker(task) for task in tasks]
    for row in rows:
        print(json.dumps(row, ensure_ascii=False), flush=True)
    output = ROOT / args.output
    sources = [
        "data/mission_templates.yaml",
        "data/guest_skills.yaml",
        "data/guest_templates.yaml",
        "data/guest_growth_rules.yaml",
        "data/troop_templates.yaml",
        "data/technology_templates.yaml",
        "gameplay/services/city_defense_rules.py",
        "guests/services/skills.py",
    ]
    sources += [str(path.relative_to(ROOT)) for path in sorted((ROOT / "data/guests").glob("*.yaml"))]
    sources += [str(path.relative_to(ROOT)) for path in sorted((ROOT / "battle").rglob("*.py"))]
    report = dict(
        schema_version=1,
        engine=CURRENT_BATTLE_ENGINE_VERSION,
        rng_version=CURRENT_RNG_VERSION,
        seed_start=args.seed_start,
        seeds=seeds,
        profiles=PROFILES,
        profile_specs=_serialize_profile_specs(),
        rows=rows,
        mission_inputs={mission["key"]: mission for mission in missions},
        methodology=METHODOLOGY,
        total_battles=len(rows) * len(indices) * seeds,
        elapsed_seconds=round(time.monotonic() - started, 2),
        source_sha256={source: hashlib.sha256((ROOT / source).read_bytes()).hexdigest() for source in sources},
    )
    output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    if not args.pilot and not args.mission:
        export_ratings(report, args.output, args.ratings_output)
    print(json.dumps(dict(output=str(output), battles=report["total_battles"], seconds=report["elapsed_seconds"])))


if __name__ == "__main__":
    main()
