"""七夕初级任务「秋夕断鹊桥」、牛郎/织女双人联动技能、鹊桥进度累计与召唤闭环测试。"""

from __future__ import annotations

import random
from importlib import import_module
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from django.apps import apps
from django.db import connection
from django.test import override_settings
from django.urls import reverse

from battle.combatants_pkg.core import Combatant
from battle.random_context import CURRENT_BATTLE_ENGINE_VERSION
from battle.report_compaction import compact_rounds_for_storage
from battle.simulation.attack_execution import perform_attack
from battle.support_effects import (
    advance_caster_support_effects_on_turn_start,
    advance_support_effects_for_round,
    apply_support_incoming_damage,
    apply_support_outgoing_damage,
    capture_active_support_effects,
    consume_active_support_effects,
    execute_support_active_skill,
)
from core.exceptions import GuestAlreadyOwnedError, GuestCapacityFullError, GuestError
from core.game_data.item_catalog import load_item_templates_payload
from gameplay.models import InventoryItem, ItemTemplate, MissionRun, MissionTemplate, QixiMagpieProgress
from gameplay.services.inventory.use import use_inventory_item
from gameplay.services.manor.core import ensure_manor
from gameplay.services.missions import finalize_mission_run
from gameplay.services.qixi_magpie import (
    NIULANG_SKILL_KEY,
    NIULANG_SKILL_NAME,
    NIULANG_TEMPLATE_KEY,
    QIUXI_MISSION_KEY,
    QIXI_MAGPIE_TARGET_PROGRESS,
    ZHINV_SKILL_KEY,
    ZHINV_TEMPLATE_KEY,
    record_qixi_magpie_progress_from_report,
    summon_zhinv_from_magpie_bridge,
)
from guests.models import Guest, GuestRarity, GuestSkill, GuestTemplate, Skill
from guests.services.roster import dismiss_guest
from guests.services.skills import forget_guest_skill, is_unforgettable_skill

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "data"
migration_0340 = import_module("gameplay.migrations.0340_qiuxi_duan_queqiao_mission")


def _load_yaml(relative_path: str) -> dict:
    path = DATA / relative_path
    if relative_path == "item_templates.yaml":
        return load_item_templates_payload(path)
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def _make_combatant(
    *,
    name: str,
    side: str,
    template_key: str,
    hp: int = 2000,
    max_hp: int = 2000,
    attack: int = 400,
    intellect_attr: int = 300,
    force_attr: int = 300,
    defense: int = 120,
    agility: int = 100,
    luck: int = 300,
    kind: str = "guest",
    skills: list[dict] | None = None,
    guest_id: int | None = None,
    combatant_slot: int = 0,
) -> Combatant:
    return Combatant(
        name=name,
        side=side,
        rarity="purple",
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


def _skill_payload_from_yaml(skill_key: str) -> dict:
    skills = {row["key"]: row for row in _load_yaml("guest_skills.yaml")["skills"]}
    row = dict(skills[skill_key])
    row["trigger_chance"] = 1.0
    return row


def test_qiuxi_duan_queqiao_yaml_contract_and_avatars():
    missions = {row["key"]: row for row in _load_yaml("mission_templates.yaml")["missions"]}
    mission = missions[QIUXI_MISSION_KEY]

    assert mission["name"] == "秋夕断鹊桥"
    assert mission["difficulty"] == "junior"
    assert mission["display_order"] == 12
    assert mission["guest_only"] is True
    assert mission["daily_limit"] == 3
    assert mission["mission_card_daily_limit"] == 3
    assert mission["drop_table"] == {"silver": 15000, "mission_chest_v3_qiuxi_duan_queqiao": 1}
    assert [row["key"] for row in mission["enemy_guests"]] == [
        "task_qiuxi_tianhe_xunzu",
        "task_qiuxi_quque_sili",
        "task_qiuxi_yuzan_xiaowei",
    ]

    special_green = {row["key"]: row for row in _load_yaml("guests/special.yaml")["heroes"]["green"]}
    for key, avatar in (
        ("task_qiuxi_tianhe_xunzu", "monkey/任务/守卫.png"),
        ("task_qiuxi_quque_sili", "monkey/任务/清算符诏.png"),
        ("task_qiuxi_yuzan_xiaowei", "monkey/任务/金甲神兵.png"),
    ):
        entry = special_green[key]
        assert entry["recruitable"] is False
        assert entry["avatar"] == avatar
        assert (DATA / "images" / "guests" / avatar).is_file()

    original = _load_yaml("guests/original.yaml")["heroes"]
    niulang = next(row for row in original["blue"] if row["key"] == NIULANG_TEMPLATE_KEY)
    zhinv = next(row for row in original["purple"] if row["key"] == ZHINV_TEMPLATE_KEY)
    assert (niulang["name"], niulang["archetype"], niulang["recruitable"]) == ("牛郎", "military", False)
    assert niulang["skills"] == [NIULANG_SKILL_KEY]
    assert niulang["avatar"] == "40-08_牛郎.png"
    assert (DATA / "images" / "guests" / niulang["avatar"]).is_file()

    assert (zhinv["name"], zhinv["archetype"], zhinv["recruitable"]) == ("织女", "civil", False)
    assert zhinv["skills"] == [ZHINV_SKILL_KEY]
    assert zhinv["avatar"] == "40-07_织女.png"
    assert (DATA / "images" / "guests" / zhinv["avatar"]).is_file()

    items = {row["key"]: row for row in _load_yaml("item_templates.yaml")["items"]}
    card = items["niulang_guest_card"]
    assert card["rarity"] == "blue"
    assert card["tradeable"] is True
    assert card["effect_payload"]["exclusive_template_keys"] == [NIULANG_TEMPLATE_KEY]

    chest = items["mission_chest_v3_qiuxi_duan_queqiao"]
    fixed_keys = {row["item_key"] for row in chest["effect_payload"]["item_rewards"]}
    assert "experience_peach" not in fixed_keys
    card_group = next(g for g in chest["effect_payload"]["random_item_groups"] if g["label"] == "niulang_guest_card")
    assert card_group["chance"] == 0.1
    assert card_group["choices"] == [{"item_key": "niulang_guest_card", "weight": 1}]
    fangdajing_group = next(g for g in chest["effect_payload"]["random_item_groups"] if g["label"] == "fangdajing")
    assert fangdajing_group == {
        "label": "fangdajing",
        "chance": 0.2,
        "min_quantity": 1,
        "max_quantity": 2,
        "choices": [{"item_key": "fangdajing", "weight": 1}],
    }
    speedup_group = next(
        g for g in chest["effect_payload"]["random_item_groups"] if g["label"] == "recruitment_speedup_card"
    )
    assert speedup_group == {
        "label": "recruitment_speedup_card",
        "chance": 0.1,
        "min_quantity": 1,
        "max_quantity": 1,
        "choices": [{"item_key": "recruitment_speedup_card", "weight": 1}],
    }


def test_arena_magpie_progress_hooks_restricted_to_three_arena_modes():
    arena_dir = ROOT / "gameplay" / "services" / "arena"
    hooked = {
        path.name
        for path in arena_dir.glob("*.py")
        if "record_qixi_magpie_progress_from_report" in path.read_text(encoding="utf-8")
    }
    assert hooked == {"match_helpers.py", "coop_core.py", "wheel_core.py"}


def test_zhinv_cloud_brocade_prioritizes_niulang_and_persists_two_rounds():
    zhinv_skill = _skill_payload_from_yaml(ZHINV_SKILL_KEY)

    # 1. 无牛郎在队：选择生命比例最低的存活门客（忽略护院），10% 减伤持续 2 回合 + 少量回血
    zhinv = _make_combatant(
        name="织女",
        side="attacker",
        template_key=ZHINV_TEMPLATE_KEY,
        hp=1500,
        max_hp=2000,
        intellect_attr=400,
        skills=[zhinv_skill],
        combatant_slot=1,
    )
    ally_low = _make_combatant(
        name="残血队友",
        side="attacker",
        template_key="ally_other",
        hp=400,
        max_hp=2000,
        combatant_slot=2,
    )
    ally_troop = _make_combatant(
        name="刀客",
        side="attacker",
        template_key="dao_ke",
        kind="troop",
        hp=10,
        max_hp=2000,
        combatant_slot=3,
    )
    enemy = _make_combatant(
        name="玉簪校尉",
        side="defender",
        template_key="task_qiuxi_yuzan_xiaowei",
        hp=5000,
        max_hp=5000,
        combatant_slot=1,
    )
    zhinv.current_round = 1
    events = execute_support_active_skill(
        zhinv,
        zhinv_skill,
        attacker_team=[zhinv, ally_low, ally_troop],
        defender_team=[enemy],
    )
    assert len(events) == 1
    assert events[0]["target_name"] == "残血队友"
    assert events[0]["healed"] == 100  # 2000 * 5% = 100
    assert ally_low.hp == 500
    assert ally_troop.hp == 10
    assert pytest.approx(apply_support_incoming_damage(ally_low, 1000.0), rel=1e-4) == 900.0

    # 已处于云锦护佑态时再次触发：刷新回合数并允许继续回血，但减伤倍率不叠加
    refresh_events = execute_support_active_skill(
        zhinv,
        zhinv_skill,
        attacker_team=[zhinv, ally_low, ally_troop],
        defender_team=[enemy],
    )
    assert refresh_events[0]["healed"] == 100
    assert ally_low.hp == 600
    assert "刷新所受伤害-10%" in refresh_events[0]["detail_message"]
    assert pytest.approx(apply_support_incoming_damage(ally_low, 1000.0), rel=1e-4) == 900.0

    # v17 统一回合规则：第 2 回合织女行动开始后剩余 1 回合，减伤仍生效
    advance_support_effects_for_round([zhinv, ally_low], [enemy], round_no=2)
    advance_caster_support_effects_on_turn_start(zhinv, [zhinv, ally_low], [enemy], round_no=2)
    assert pytest.approx(apply_support_incoming_damage(ally_low, 1000.0), rel=1e-4) == 900.0
    # 第 3 回合织女行动前：仍处于第 2 轮周期内，减伤有效；织女行动开始时 2 回合期满消散
    advance_support_effects_for_round([zhinv, ally_low], [enemy], round_no=3)
    assert pytest.approx(apply_support_incoming_damage(ally_low, 1000.0), rel=1e-4) == 900.0
    advance_caster_support_effects_on_turn_start(zhinv, [zhinv, ally_low], [enemy], round_no=3)
    assert pytest.approx(apply_support_incoming_damage(ally_low, 1000.0), rel=1e-4) == 1000.0

    # 2. 残局仅织女自己存活：允许对自己释放减伤与回血
    solo_zhinv = _make_combatant(
        name="织女",
        side="attacker",
        template_key=ZHINV_TEMPLATE_KEY,
        hp=1000,
        max_hp=2000,
        intellect_attr=400,
        skills=[zhinv_skill],
    )
    solo_zhinv.current_round = 1
    solo_events = execute_support_active_skill(
        solo_zhinv,
        zhinv_skill,
        attacker_team=[solo_zhinv],
        defender_team=[enemy],
    )
    assert solo_events[0]["target_name"] == "织女"
    assert solo_zhinv.hp == 1100
    assert pytest.approx(apply_support_incoming_damage(solo_zhinv, 1000.0), rel=1e-4) == 900.0

    # 3. 牛郎在队且存活：即便其他队友血量比例更低，仍优先给牛郎释放，减伤 15% 且回血上限提高至 8%
    zhinv_bond = _make_combatant(
        name="织女",
        side="attacker",
        template_key=ZHINV_TEMPLATE_KEY,
        hp=1800,
        max_hp=2000,
        intellect_attr=400,
        skills=[zhinv_skill],
        combatant_slot=1,
    )
    niulang = _make_combatant(
        name="牛郎",
        side="attacker",
        template_key=NIULANG_TEMPLATE_KEY,
        hp=1500,
        max_hp=3000,
        combatant_slot=2,
    )
    dying_ally = _make_combatant(
        name="濒死队友",
        side="attacker",
        template_key="other_guest",
        hp=100,
        max_hp=2000,
        combatant_slot=3,
    )
    zhinv_bond.current_round = 1
    bond_events = execute_support_active_skill(
        zhinv_bond,
        zhinv_skill,
        attacker_team=[zhinv_bond, niulang, dying_ally],
        defender_team=[enemy],
    )
    assert bond_events[0]["target_name"] == "牛郎"
    assert bond_events[0]["effect"] == "鹊桥同心·云锦护佑"
    assert bond_events[0]["detail_message"] == "织锦相护，所受伤害-15%（持续 2 回合）"
    assert bond_events[0]["healed"] == 240  # 3000 * 8% = 240
    assert pytest.approx(apply_support_incoming_damage(niulang, 1000.0), rel=1e-4) == 850.0
    assert bond_events[0]["healed"] > events[0]["healed"]
    assert dying_ally.hp == 100

    # 牛郎已处于护佑态时再次触发：刷新持续回合且允许继续回血
    bond_refresh_events = execute_support_active_skill(
        zhinv_bond,
        zhinv_skill,
        attacker_team=[zhinv_bond, niulang, dying_ally],
        defender_team=[enemy],
    )
    assert bond_refresh_events[0]["healed"] == 240
    assert niulang.hp == 1980
    assert bond_refresh_events[0]["detail_message"] == "织锦相护，刷新所受伤害-15%（持续 2 回合）"
    assert pytest.approx(apply_support_incoming_damage(niulang, 1000.0), rel=1e-4) == 850.0


def test_hybrid_active_skills_deal_damage_and_trigger_niulang_zhinv_bond():
    niulang_skill = _skill_payload_from_yaml(NIULANG_SKILL_KEY)
    zhinv_skill = _skill_payload_from_yaml(ZHINV_SKILL_KEY)

    niulang = _make_combatant(
        name="牛郎",
        side="attacker",
        template_key=NIULANG_TEMPLATE_KEY,
        hp=1200,
        max_hp=2000,
        attack=350,
        force_attr=350,
        agility=120,
        skills=[niulang_skill],
        guest_id=101,
        combatant_slot=1,
    )
    zhinv = _make_combatant(
        name="织女",
        side="attacker",
        template_key=ZHINV_TEMPLATE_KEY,
        hp=1400,
        max_hp=2000,
        attack=350,
        intellect_attr=450,
        agility=110,
        skills=[zhinv_skill],
        guest_id=102,
        combatant_slot=2,
    )
    enemy1 = _make_combatant(
        name="天河巡卒",
        side="defender",
        template_key="task_qiuxi_tianhe_xunzu",
        hp=5000,
        max_hp=5000,
        combatant_slot=1,
    )
    enemy2 = _make_combatant(
        name="驱鹊司吏",
        side="defender",
        template_key="task_qiuxi_quque_sili",
        hp=5000,
        max_hp=5000,
        combatant_slot=2,
    )
    niulang.current_round = 1
    zhinv.current_round = 1

    # 牛郎发动「星河唤鹊」：既有伤害爆发段（命中2敌），又有织女存活时的「鹊桥同心·鹊影助势」鼓舞（不再自回血）
    niulang_event = perform_attack(
        niulang,
        [niulang, zhinv],
        [enemy1, enemy2],
        random.Random(42),
        battle_engine_version=CURRENT_BATTLE_ENGINE_VERSION,
    )
    assert niulang_event is not None
    assert NIULANG_SKILL_NAME in niulang_event["skills"]
    assert enemy1.hp < 5000 or enemy2.hp < 5000
    assert niulang.hp == 1200
    support_before = niulang_event.get("support_active_events_before") or []
    assert len(support_before) == 1
    assert support_before[0]["target_name"] == "织女"
    assert support_before[0]["effect"] == "鹊桥同心·鹊影助势"
    assert support_before[0]["detail_message"] == "挥鞭唤鹊相助，下一次行动伤害+12%（对护院效果减半）"
    assert pytest.approx(apply_support_outgoing_damage(zhinv, enemy1, 1000.0), rel=1e-4) == 1120.0

    # 织女行动结束后，鹊桥同心的一次性鼓舞增伤消耗完毕；同时「云锦织霞」也正常打伤害并挂护佑
    captured = capture_active_support_effects(zhinv)
    zhinv_event = perform_attack(
        zhinv,
        [niulang, zhinv],
        [enemy1, enemy2],
        random.Random(99),
        battle_engine_version=CURRENT_BATTLE_ENGINE_VERSION,
    )
    consume_active_support_effects(zhinv, captured)
    assert zhinv_event is not None
    assert "云锦织霞" in zhinv_event["skills"]
    assert zhinv_event.get("support_active_events_before")
    assert pytest.approx(apply_support_outgoing_damage(zhinv, enemy1, 1000.0), rel=1e-4) == 1000.0
    assert pytest.approx(apply_support_incoming_damage(niulang, 1000.0), rel=1e-4) == 850.0

    # 战报落库压缩后仍完整保留 actor_template_key、skills 与伴生护佑事件
    compacted = compact_rounds_for_storage([{"round": 1, "events": [niulang_event, zhinv_event]}])
    assert compacted[0]["events"][0]["actor_template_key"] == NIULANG_TEMPLATE_KEY
    assert NIULANG_SKILL_NAME in compacted[0]["events"][0]["skills"]
    assert compacted[0]["events"][1]["support_active_events_before"]


@pytest.mark.django_db
def test_migration_0340_full_qixi_lifecycle_progress_summon_dismiss_and_ui(tmp_path, django_user_model, client):
    with override_settings(MEDIA_ROOT=str(tmp_path)):
        schema = SimpleNamespace(connection=connection)
        for _ in range(2):
            migration_0340.apply_qiuxi_duan_queqiao_mission(apps, schema)

        mission = MissionTemplate.objects.get(key=QIUXI_MISSION_KEY)
        assert mission.name == "秋夕断鹊桥"
        assert mission.guest_only is True
        assert mission.display_order == 12

        niulang_tpl = GuestTemplate.objects.get(key=NIULANG_TEMPLATE_KEY)
        zhinv_tpl = GuestTemplate.objects.get(key=ZHINV_TEMPLATE_KEY)
        assert list(niulang_tpl.initial_skills.values_list("key", flat=True)) == [NIULANG_SKILL_KEY]
        assert list(zhinv_tpl.initial_skills.values_list("key", flat=True)) == [ZHINV_SKILL_KEY]
        assert is_unforgettable_skill(Skill.objects.get(key=NIULANG_SKILL_KEY)) is True
        assert is_unforgettable_skill(Skill.objects.get(key=ZHINV_SKILL_KEY)) is True

        user = django_user_model.objects.create_user(username="qixi_player", password="password123")
        manor = ensure_manor(user)
        client.force_login(user)

        # 1. 使用牛郎门客卡招募牛郎（自带星河唤鹊），且同一庄园不可重复使用
        card_tpl = ItemTemplate.objects.get(key="niulang_guest_card")
        inv = InventoryItem.objects.create(
            manor=manor,
            template=card_tpl,
            quantity=3,
            storage_location=InventoryItem.StorageLocation.WAREHOUSE,
        )
        use_inventory_item(inv, manor)
        niulang = manor.guests.select_related("template").get(template=niulang_tpl)
        assert list(niulang.skills.values_list("key", flat=True)) == [NIULANG_SKILL_KEY]

        with pytest.raises(GuestAlreadyOwnedError):
            use_inventory_item(inv, manor)

        # 2. 专属技能不可遗忘（服务层与视图层均拦截）
        niulang_gs = niulang.guest_skills.get(skill__key=NIULANG_SKILL_KEY)
        with pytest.raises(GuestError, match="不可遗忘"):
            forget_guest_skill(niulang, niulang_gs.pk)

        resp_forget = client.post(
            reverse("guests:forget_skill", args=[niulang.pk]),
            {"guest_skill_id": niulang_gs.pk},
        )
        assert resp_forget.status_code == 302
        assert GuestSkill.objects.filter(pk=niulang_gs.pk).exists()

        # 3. 战报进度结算：单场最多计 3 次，本任务 +2，其余战斗 +1，同 source_key 幂等
        five_trigger_report = SimpleNamespace(
            rounds=[
                {
                    "round": idx,
                    "events": [
                        {
                            "side": "attacker",
                            "actor_guest_id": niulang.pk,
                            "actor_template_key": NIULANG_TEMPLATE_KEY,
                            "skills": [NIULANG_SKILL_NAME],
                        }
                    ],
                }
                for idx in range(1, 6)
            ]
        )
        # 秋夕断鹊桥：5 次发动封顶 3 次 * 2 = +6
        delta_qixi = record_qixi_magpie_progress_from_report(
            five_trigger_report,
            per_trigger=2,
            source_key="mission_run:9001",
            attacker_manor_id=manor.pk,
            allowed_sides=("attacker",),
        )
        assert delta_qixi == {manor.pk: 6}
        # 重复同 source_key 幂等不加
        assert (
            record_qixi_magpie_progress_from_report(
                five_trigger_report,
                per_trigger=2,
                source_key="mission_run:9001",
                attacker_manor_id=manor.pk,
                allowed_sides=("attacker",),
            )
            == {}
        )
        # 竞技场快照战斗（actor_guest_id=None，依赖 defender_manor_id）：封顶 3 次 * 1 = +3
        arena_snapshot_report = SimpleNamespace(
            rounds=[
                {
                    "round": idx,
                    "events": [
                        {
                            "side": "defender",
                            "actor_guest_id": None,
                            "actor_template_key": NIULANG_TEMPLATE_KEY,
                            "skills": [NIULANG_SKILL_NAME],
                        }
                    ],
                }
                for idx in range(1, 5)
            ]
        )
        delta_arena = record_qixi_magpie_progress_from_report(
            arena_snapshot_report,
            per_trigger=1,
            source_key="battle_report:9002",
            defender_manor_id=manor.pk,
        )
        assert delta_arena == {manor.pk: 3}
        assert QixiMagpieProgress.objects.get(manor=manor).progress == 9

        # 蓝升紫牛郎模板 key（guest_rarity_conversion_*）同样正常计入
        promoted_report = SimpleNamespace(
            rounds=[
                {
                    "round": 1,
                    "events": [
                        {
                            "side": "attacker",
                            "actor_guest_id": niulang.pk,
                            "actor_template_key": f"guest_rarity_conversion_purple_{niulang_tpl.pk}",
                            "skills": [NIULANG_SKILL_NAME],
                        }
                    ],
                }
            ]
        )
        assert record_qixi_magpie_progress_from_report(
            promoted_report,
            per_trigger=1,
            source_key="battle_report:9003",
            attacker_manor_id=manor.pk,
        ) == {manor.pk: 1}
        assert QixiMagpieProgress.objects.get(manor=manor).progress == 10

        # 4. 门客详情页展示进度条，且不可遗忘技能显示禁用态遗忘按钮（与普通技能样式对齐）
        detail_resp = client.get(reverse("guests:detail", args=[niulang.pk]))
        html = detail_resp.content.decode()
        assert "10 / 500" in html
        assert "qixi-magpie-hint" not in html
        assert "秋夕断鹊桥每次 +2" not in html
        assert "专属不可遗忘" not in html
        assert "牛郎专属技能（不可遗忘）：" not in html
        assert reverse("guests:forget_skill", args=[niulang.pk]) not in html
        assert 'class="tw-btn-secondary" disabled title="不可遗忘">遗忘技能</button>' in html
        assert reverse("guests:summon_zhinv", args=[niulang.pk]) not in html

        dismiss_guest(niulang)
        inv.refresh_from_db()
        use_inventory_item(inv, manor)
        niulang = manor.guests.select_related("template").get(template=niulang_tpl)
        assert QixiMagpieProgress.objects.get(manor=manor).progress == 10

        # 5. 攒满 500 后展示【召唤织女】按钮；满员时不扣进度；有空位时成功召唤织女
        QixiMagpieProgress.objects.filter(manor=manor).update(progress=QIXI_MAGPIE_TARGET_PROGRESS)
        detail_ready = client.get(reverse("guests:detail", args=[niulang.pk])).content.decode()
        assert "500 / 500" in detail_ready
        assert reverse("guests:summon_zhinv", args=[niulang.pk]) in detail_ready

        # 填满聚贤庄测试容量保护
        filler_tpl = GuestTemplate.objects.create(
            key="qixi_filler_guest",
            name="凑数门客",
            archetype="military",
            rarity=GuestRarity.BLACK,
            recruitable=True,
        )
        fillers = []
        while manor.active_guest_count < manor.guest_capacity:
            fillers.append(Guest.objects.create(manor=manor, template=filler_tpl, custom_name="路人"))

        with pytest.raises(GuestCapacityFullError):
            summon_zhinv_from_magpie_bridge(manor, niulang.pk)
        assert QixiMagpieProgress.objects.get(manor=manor).progress == QIXI_MAGPIE_TARGET_PROGRESS

        # 腾出一个空位，走真实 POST 接口召唤织女
        fillers.pop().delete()
        summon_resp = client.post(reverse("guests:summon_zhinv", args=[niulang.pk]))
        assert summon_resp.status_code == 302
        zhinv = manor.guests.select_related("template").get(template=zhinv_tpl)
        assert list(zhinv.skills.values_list("key", flat=True)) == [ZHINV_SKILL_KEY]
        progress_row = QixiMagpieProgress.objects.get(manor=manor)
        assert progress_row.progress == 0
        assert progress_row.summoned_count == 1

        # 已拥有织女时：牛郎详情页显示已重逢且隐藏 0/500 进度，战斗不累加进度，重复召唤被拦截，织女技能不可遗忘
        detail_done = client.get(reverse("guests:detail", args=[niulang.pk])).content.decode()
        assert "鹊桥已成 · 织女已入庄" in detail_done
        assert "0 / 500" not in detail_done
        assert (
            record_qixi_magpie_progress_from_report(
                five_trigger_report,
                per_trigger=2,
                source_key="mission_run:9999",
                attacker_manor_id=manor.pk,
            )
            == {}
        )
        assert QixiMagpieProgress.objects.get(manor=manor).progress == 0
        with pytest.raises(GuestAlreadyOwnedError):
            summon_zhinv_from_magpie_bridge(manor, niulang.pk)
        with pytest.raises(GuestError, match="不可遗忘"):
            forget_guest_skill(zhinv, zhinv.guest_skills.get(skill__key=ZHINV_SKILL_KEY).pk)

        # 重生卡只清理普通技能，必须保留牛郎与织女的不可遗忘专属技能
        from gameplay.services.inventory.guest_items import use_guest_rebirth_card

        extra_skill, _ = Skill.objects.get_or_create(
            key="qixi_test_normal_skill",
            defaults={"name": "测试普通技", "rarity": "green", "kind": "active"},
        )
        rebirth_tpl, _ = ItemTemplate.objects.get_or_create(
            key="guest_rebirth_card_qixi_test",
            defaults={
                "name": "测试重生卡",
                "effect_type": ItemTemplate.EffectType.TOOL,
                "effect_payload": {"action": "rebirth_guest"},
                "is_usable": True,
            },
        )
        rebirth_inv = InventoryItem.objects.create(manor=manor, template=rebirth_tpl, quantity=2)
        GuestSkill.objects.create(guest=niulang, skill=extra_skill)
        GuestSkill.objects.create(guest=zhinv, skill=extra_skill)
        rebirth_res_nl = use_guest_rebirth_card(manor, rebirth_inv, niulang.pk)
        assert rebirth_res_nl["skills_cleared"] == 1
        assert list(niulang.skills.values_list("key", flat=True)) == [NIULANG_SKILL_KEY]
        rebirth_inv.refresh_from_db()
        rebirth_res_zn = use_guest_rebirth_card(manor, rebirth_inv, zhinv.pk)
        assert rebirth_res_zn["skills_cleared"] == 1
        assert list(zhinv.skills.values_list("key", flat=True)) == [ZHINV_SKILL_KEY]

        # 6. 遣散织女后，允许重新攒进度并再次召唤
        dismiss_guest(zhinv)
        assert record_qixi_magpie_progress_from_report(
            five_trigger_report,
            per_trigger=2,
            source_key="mission_run:10001",
            attacker_manor_id=manor.pk,
        ) == {manor.pk: 6}
        QixiMagpieProgress.objects.filter(manor=manor).update(progress=QIXI_MAGPIE_TARGET_PROGRESS)
        zhinv_again = summon_zhinv_from_magpie_bridge(manor, niulang.pk)
        assert zhinv_again.template.key == ZHINV_TEMPLATE_KEY
        assert QixiMagpieProgress.objects.get(manor=manor).summoned_count == 2

        # 7. 验证任务撤退不累计进度，正常完结才累计进度
        dismiss_guest(zhinv_again)
        QixiMagpieProgress.objects.filter(manor=manor).update(progress=0)
        from django.utils import timezone

        from battle.models import BattleReport

        now = timezone.now()
        report_retreat = BattleReport.objects.create(
            manor=manor,
            opponent_name="秋夕断鹊桥",
            battle_type="task1",
            rounds=five_trigger_report.rounds,
            winner="attacker",
            starts_at=now,
            completed_at=now,
        )
        run_retreat = MissionRun.objects.create(
            manor=manor,
            mission=mission,
            battle_report=report_retreat,
            is_retreating=True,
        )
        run_retreat.guests.add(niulang)
        finalize_mission_run(run_retreat)
        assert QixiMagpieProgress.objects.get(manor=manor).progress == 0

        report_finish = BattleReport.objects.create(
            manor=manor,
            opponent_name="秋夕断鹊桥",
            battle_type="task1",
            rounds=five_trigger_report.rounds,
            winner="attacker",
            starts_at=now,
            completed_at=now,
        )
        run_finish = MissionRun.objects.create(
            manor=manor,
            mission=mission,
            battle_report=report_finish,
            is_retreating=False,
        )
        run_finish.guests.add(niulang)
        finalize_mission_run(run_finish)
        assert QixiMagpieProgress.objects.get(manor=manor).progress == 6

        # 8. 验证迁移可逆
        migration_0340.revert_qiuxi_duan_queqiao_mission(apps, schema)
        assert not MissionTemplate.objects.filter(key=QIUXI_MISSION_KEY).exists()
