"""倩女幽魂模板同步、限定技能书及初始技能保护。"""

from importlib import import_module
from types import SimpleNamespace

import pytest
from django.apps import apps
from django.db import connection

from core.exceptions import GuestError, GuestNotRequirementError
from gameplay.models import InventoryItem, ItemTemplate, MissionTemplate
from gameplay.services.qiannv import rescue_mission
from guests.guest_rules import compute_guest_max_hp
from guests.models import GearItem, GearTemplate, Guest, GuestSkill, GuestTemplate, Skill
from guests.services.skills import (
    collect_unmet_skill_requirements,
    forget_guest_skill,
    is_unforgettable_skill,
    learn_guest_skill,
)

migration = import_module("gameplay.migrations.0353_qiannv_content")


@pytest.mark.django_db
def test_qiannv_content_sync_and_skill_book(tmp_path, settings, manor_with_user):
    settings.MEDIA_ROOT = str(tmp_path)
    manor, _ = manor_with_user
    for _ in range(2):
        migration.apply_qiannv_content(apps, SimpleNamespace(connection=connection))

    mission = MissionTemplate.objects.get(key="qiannv_youhun")
    rescue = rescue_mission(mission)
    assert mission.pk == rescue.pk
    assert mission.drop_table == {"silver": 80000, "mission_chest_v3_qiannv_youhun": 1}
    assert mission.daily_limit == mission.mission_card_daily_limit == 3
    assert rescue.enemy_technology["guest_bonus"] > mission.enemy_technology["guest_bonus"]
    assert sum(rescue.enemy_troops.values()) > sum(mission.enemy_troops.values())
    for variant in (mission, rescue):
        assert len(variant.enemy_guests) == 5
        for row in variant.enemy_guests:
            template = GuestTemplate.objects.get(key=row["key"])
            assert not template.recruitable and template.avatar.storage.exists(template.avatar.name)
            if row.get("skills"):
                assert Skill.objects.filter(key__in=row["skills"]).count() == len(row["skills"])
    assert GearTemplate.objects.filter(key__in=["equip_chixiajian", "equip_tianshidaopao"]).count() == 2
    assert ItemTemplate.objects.filter(key__in=migration.ITEM_KEYS).count() == len(migration.ITEM_KEYS)
    assert not ItemTemplate.objects.get(key="mission_chest_v3_qiannv_youhun").tradeable

    sync = import_module("gameplay.migrations.0355_haoran_bond").sync_haoran
    Skill.objects.filter(key="qn_haoran").update(rarity="blue", damage_formula={})
    MissionTemplate.objects.filter(pk=mission.pk).update(description="旧简介")
    GuestTemplate.objects.filter(key="orig_yan_chixia").update(flavor="旧简介")
    sync(apps, SimpleNamespace(connection=connection))
    mission.refresh_from_db()
    assert "八个纸人" in mission.description
    assert "剑匣" in GuestTemplate.objects.get(key="orig_yan_chixia").flavor
    formulas = {
        row["key"]: row.get("damage_formula") for row in migration._tiangong._load_yaml("guest_skills.yaml")["skills"]
    }
    haoran = Skill.objects.get(key="qn_haoran")
    assert haoran.rarity == "purple" and haoran.kind == "active"
    assert haoran.damage_formula == formulas["five_thunder_descent"]
    assert haoran.passive_config["xiaoqian_formula"] == formulas["brahma_true_fire"]

    weight_sync = import_module("gameplay.migrations.0356_haoran_target_weight").sync_haoran_weight
    Skill.objects.filter(pk=haoran.pk).update(passive_config={}, description="旧说明")
    weight_sync(apps, SimpleNamespace(connection=connection))
    haoran.refresh_from_db()
    assert "正气内敛" in haoran.description
    assert haoran.passive_config["xiaoqian_formula"] == formulas["brahma_true_fire"]
    assert haoran.passive_config["triggers"][0]["timing"] == "battle_start"

    exclusive_sync = import_module("gameplay.migrations.0357_qiannv_exclusive_skills").sync_exclusive_skills
    Skill.objects.filter(key__in=["qn_bailing", "qn_qiankun"]).update(damage_formula={}, passive_config={})
    exclusive_sync(apps, SimpleNamespace(connection=connection))
    bailing = Skill.objects.get(key="qn_bailing")
    qiankun = Skill.objects.get(key="qn_qiankun")
    assert bailing.damage_formula == formulas["qn_bailing"] and bailing.damage_formula["base"] == 1250
    assert bailing.passive_config["triggers"][0]["timing"] == "battle_start"
    assert qiankun.damage_formula == formulas["qn_qiankun"] and qiankun.damage_formula["base"] == 800
    assert "剑气" in qiankun.description

    card = ItemTemplate.objects.get(key="qn_ning_card")
    book = ItemTemplate.objects.get(key="qn_tiandi_book")
    assert card.default_bound and not card.tradeable
    assert not book.default_bound and book.tradeable
    assert card.effect_payload["exclusive_template_keys"] == ["orig_ning_caichen"]
    rescue_black = next(row for row in rescue.enemy_guests if row["key"] == "task_qn_black")
    assert rescue_black["skills"] == ["city_felling_strike", "qn_black_elite"]

    opt_sync = import_module("gameplay.migrations.0358_qiannv_optimizations").sync_qiannv_optimizations
    ItemTemplate.objects.filter(pk=book.pk).update(tradeable=False, default_bound=True, description="旧秘术")
    old_chixia_stats = {"hp": 260, "force": 58, "intellect": 32, "defense": 8, "agility": 12, "troop_capacity": 9}
    chixia = ItemTemplate.objects.get(key="equip_chixiajian")
    chixia_gear = GearTemplate.objects.get(key="equip_chixiajian")
    ItemTemplate.objects.filter(pk=chixia.pk).update(
        image="items/equip_tuwujian.webp",
        effect_payload={"required_level": 65, **old_chixia_stats},
    )
    GearTemplate.objects.filter(pk=chixia_gear.pk).update(extra_stats=old_chixia_stats)
    wearer = Guest.objects.create(
        manor=manor,
        template=GuestTemplate.objects.get(key="orig_yan_chixia"),
        level=70,
        force=200,
        intellect=120,
        defense_stat=100,
        agility=80,
        hp_bonus=260,
        troop_capacity_bonus=9,
    )
    wearer.current_hp = compute_guest_max_hp(wearer)
    wearer.save(update_fields=["current_hp"])
    GearItem.objects.create(manor=manor, template=chixia_gear, guest=wearer)
    chixia_affix = ItemTemplate.objects.create(
        key="affix_force__equip_chixiajian",
        name="力量之赤霞剑",
        effect_type="equip_weapon",
        rarity="orange",
        image="items/equip_tuwujian.webp",
        effect_payload={
            "required_level": 65,
            "equipment_base_key": "equip_chixiajian",
            "equipment_affix": "force",
            "force": 68,
        },
    )
    bound_stock = InventoryItem.objects.create(manor=manor, template=book, quantity=4, bound_quantity=4)
    MissionTemplate.objects.filter(pk=mission.pk).update(description="旧简介")
    GuestTemplate.objects.filter(key="orig_ning_caichen").update(flavor="旧简介")
    GuestTemplate.objects.filter(key="orig_yan_chixia").update(
        attribute_weights={"force": 45, "intellect": 25, "defense": 15, "agility": 15}
    )
    Skill.objects.filter(key__in=["qn_haoran", "qn_bailing", "qn_qiankun", "qn_tiandi"]).update(description="旧说明")
    Skill.objects.filter(key="qn_qiankun").update(
        damage_formula={"base": 950, "ally": {"force": 5.5, "intellect": 2.5, "luck": 0.3}, "enemy": {"defense": 0.3}}
    )
    opt_sync(apps, SimpleNamespace(connection=connection))
    book.refresh_from_db()
    chixia.refresh_from_db()
    chixia_gear.refresh_from_db()
    chixia_affix.refresh_from_db()
    wearer.refresh_from_db()
    bound_stock.refresh_from_db()
    mission.refresh_from_db()
    assert book.tradeable and not book.default_bound
    assert GuestTemplate.objects.get(key="orig_yan_chixia").attribute_weights == {
        "force": 42,
        "intellect": 20,
        "defense": 30,
        "agility": 8,
    }
    assert chixia.image.name == "items/equip_chixiajian.webp"
    assert chixia.effect_payload == {"required_level": 65, "hp": 180, "force": 62, "intellect": 24, "defense": 20}
    assert chixia_gear.extra_stats == {"hp": 180, "force": 62, "intellect": 24, "defense": 20}
    assert chixia_affix.image.name == "items/equip_chixiajian.webp"
    assert chixia_affix.effect_payload["hp"] == 180
    assert chixia_affix.effect_payload["force"] == 70
    assert chixia_affix.effect_payload["intellect"] == 20
    assert chixia_affix.effect_payload["defense"] == 16
    assert "agility" not in chixia_affix.effect_payload and "troop_capacity" not in chixia_affix.effect_payload
    assert (wearer.force, wearer.intellect, wearer.defense_stat, wearer.agility) == (204, 112, 112, 68)
    assert (wearer.hp_bonus, wearer.troop_capacity_bonus) == (180, 0)
    assert wearer.current_hp == compute_guest_max_hp(wearer)

    # 验证 0361 迁移能从旧版赤霞剑属性（智28/防16）幂等平滑迁移至新属性（智24/防20）。
    tuning_361 = import_module(
        "gameplay.migrations.0361_qiannv_chixiajian_archetype_tuning"
    ).sync_chixiajian_archetype_tuning
    prev_chixia_stats = {"hp": 180, "force": 62, "intellect": 28, "defense": 16}
    ItemTemplate.objects.filter(pk=chixia.pk).update(effect_payload={"required_level": 65, **prev_chixia_stats})
    GearTemplate.objects.filter(pk=chixia_gear.pk).update(extra_stats=prev_chixia_stats)
    Guest.objects.filter(pk=wearer.pk).update(intellect=116, defense_stat=108)
    tuning_361(apps, SimpleNamespace(connection=connection))
    chixia.refresh_from_db()
    chixia_gear.refresh_from_db()
    chixia_affix.refresh_from_db()
    wearer.refresh_from_db()
    assert chixia.effect_payload == {"required_level": 65, "hp": 180, "force": 62, "intellect": 24, "defense": 20}
    assert chixia_gear.extra_stats == {"hp": 180, "force": 62, "intellect": 24, "defense": 20}
    assert (chixia_affix.effect_payload["intellect"], chixia_affix.effect_payload["defense"]) == (20, 16)
    assert (wearer.force, wearer.intellect, wearer.defense_stat, wearer.agility) == (204, 112, 112, 68)

    # 验证 0362 迁移同步更新任务银两与兰若寺宝箱掉率。
    rebalance_362 = import_module("gameplay.migrations.0362_qiannv_drop_rate_rebalance").sync_qiannv_drop_rate_rebalance
    MissionTemplate.objects.filter(key="qiannv_youhun").update(
        drop_table={"silver": 120000, "mission_chest_v3_qiannv_youhun": 1}
    )
    ItemTemplate.objects.filter(key="mission_chest_v3_qiannv_youhun").update(
        description="旧宝箱说明",
        effect_payload={"mission_reward_version": 1, "item_rewards": [], "random_item_groups": []},
    )
    rebalance_362(apps, SimpleNamespace(connection=connection))
    mission.refresh_from_db()
    chest_tpl = ItemTemplate.objects.get(key="mission_chest_v3_qiannv_youhun")
    assert mission.drop_table == {"silver": 80000, "mission_chest_v3_qiannv_youhun": 1}
    assert "经验西瓜" in chest_tpl.description
    assert "%" not in chest_tpl.description
    groups = {g["label"]: g["chance"] for g in chest_tpl.effect_payload["random_item_groups"]}
    assert groups["兰若遗宝"] == 0.1
    assert groups["天师道袍"] == 0.04
    assert groups["赤霞剑"] == 0.02
    assert groups["天地无极秘术"] == 0.02
    assert chixia.image.storage.exists(chixia.image.name)
    assert bound_stock.quantity == 4 and bound_stock.bound_quantity == 0
    assert "八个纸人" in mission.description
    assert "兰若" in GuestTemplate.objects.get(key="orig_ning_caichen").flavor
    haoran_desc = Skill.objects.get(key="qn_haoran").description
    assert "正气内敛" in haoran_desc and "《倩女幽魂》每次+3" in haoran_desc and "普通《倩女幽魂》" not in haoran_desc
    assert "幽魂隐踪" in Skill.objects.get(key="qn_bailing").description
    qiankun_synced = Skill.objects.get(key="qn_qiankun")
    assert "剑气护体" in qiankun_synced.description
    assert qiankun_synced.damage_formula == {
        "base": 800,
        "ally": {"force": 4.0, "intellect": 2.0, "luck": 0.3},
        "enemy": {"defense": 0.3},
    }
    assert "挺身代为迎击" in Skill.objects.get(key="qn_tiandi").description
    assert set(GuestTemplate.objects.get(key="task_qn_judge").initial_skills.values_list("key", flat=True)) == {
        "qn_judge",
        "draw_enemy_blades",
    }

    tiandi = Skill.objects.get(key=book.effect_payload["skill_key"])
    assert tiandi.kind == "passive" and not is_unforgettable_skill(tiandi)
    stock = bound_stock
    impostor = Guest.objects.create(
        manor=manor, template=GuestTemplate.objects.get(key="task_qn_guard"), custom_name="燕赤霞"
    )
    assert collect_unmet_skill_requirements(impostor, tiandi)
    with pytest.raises(GuestNotRequirementError, match="仅宁采臣"):
        learn_guest_skill(impostor, tiandi, stock)
    stock.refresh_from_db()
    assert stock.quantity == 4 and stock.bound_quantity == 0

    for key, rarity, unique_key in (
        ("orig_ning_caichen", "blue", "qn_haoran"),
        ("orig_nie_xiaoqian", "purple", "qn_bailing"),
        ("orig_yan_chixia", "purple", "qn_qiankun"),
    ):
        template = GuestTemplate.objects.get(key=key)
        assert not template.recruitable and template.rarity == rarity
        assert template.avatar.storage.exists(template.avatar.name)
        unique = template.initial_skills.get()
        assert unique.key == unique_key
        guest = Guest.objects.create(manor=manor, template=template)
        original = GuestSkill.objects.create(guest=guest, skill=unique)
        with pytest.raises(GuestError, match="不可遗忘"):
            forget_guest_skill(guest, original.pk)
        assert not collect_unmet_skill_requirements(guest, tiandi)
        learned = learn_guest_skill(guest, tiandi, stock)
        assert learned.skill_id == tiandi.pk
        forget_guest_skill(guest, learned.pk)
        assert list(guest.skills.values_list("key", flat=True)) == [unique_key]
    stock.refresh_from_db()
    assert stock.quantity == 1 and stock.bound_quantity == 0
