from __future__ import annotations

from datetime import timedelta
from pathlib import Path

import pytest
import yaml
from django.core.cache import cache
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from battle.models import TroopTemplate
from core.exceptions import GuildValidationError
from core.game_data.item_catalog import load_item_templates_payload
from gameplay.models import ItemTemplate, Message, PlayerTroop, RaidRun
from gameplay.services.manor.core import ensure_manor
from gameplay.utils.template_loader import resolve_item_display_names_by_keys
from guests.models import Guest, GuestStatus, GuestTemplate
from guilds.models import Guild, GuildMember, GuildWarehouse, GuildWeeklyBossAttack, GuildWeeklyBossCycle
from guilds.services.weekly_boss import (
    execute_weekly_boss_attack,
    get_or_create_active_weekly_boss_cycle,
    get_or_create_guild_weekly_boss_instance,
    settle_due_weekly_boss_cycles,
)
from guilds.services.weekly_boss_rules import load_guild_weekly_boss_rules

pytestmark = pytest.mark.django_db

DATA_DIR = Path(__file__).resolve().parent.parent.parent / "data"


def _collect_yaml_keys(node: object, out: set[str]) -> None:
    if isinstance(node, dict):
        if isinstance(node.get("key"), str) and node["key"].strip():
            out.add(node["key"].strip())
        for val in node.values():
            _collect_yaml_keys(val, out)
    elif isinstance(node, list):
        for item in node:
            _collect_yaml_keys(item, out)


def _load_all_reference_keys() -> tuple[set[str], set[str], set[str], set[str]]:
    guest_keys: set[str] = set()
    main_doc = yaml.safe_load((DATA_DIR / "guest_templates.yaml").read_text(encoding="utf-8"))
    _collect_yaml_keys(main_doc, guest_keys)
    for path in sorted((DATA_DIR / "guests").glob("*.yaml")):
        doc = yaml.safe_load(path.read_text(encoding="utf-8"))
        _collect_yaml_keys(doc, guest_keys)

    skills_doc = yaml.safe_load((DATA_DIR / "guest_skills.yaml").read_text(encoding="utf-8")) or {}
    skill_keys = {
        str(e["key"]).strip() for e in (skills_doc.get("skills") or []) if isinstance(e, dict) and e.get("key")
    }
    troops_doc = yaml.safe_load((DATA_DIR / "troop_templates.yaml").read_text(encoding="utf-8")) or {}
    troop_keys = {
        str(e["key"]).strip() for e in (troops_doc.get("troops") or []) if isinstance(e, dict) and e.get("key")
    }
    items_doc = load_item_templates_payload((DATA_DIR / "item_templates.yaml")) or {}
    item_keys = {str(e["key"]).strip() for e in (items_doc.get("items") or []) if isinstance(e, dict) and e.get("key")}
    return guest_keys, skill_keys, troop_keys, item_keys


def _seed_weekly_boss_templates() -> TroopTemplate:
    rules = load_guild_weekly_boss_rules()
    guest_keys: set[str] = set()
    troop_keys: set[str] = {"dao_ke"}
    item_keys: set[str] = {"red_ruby", "blue_to_purple_pill"}

    for boss_cfg in rules["bosses"]:
        for stage in boss_cfg["stages"]:
            for g in stage.get("guests") or []:
                if isinstance(g, dict) and g.get("key"):
                    guest_keys.add(str(g["key"]))
            troop_keys.update((stage.get("troops") or {}).keys())

    for clear_cfg in rules["stage_clear_rewards"].values():
        item_keys.update(((clear_cfg or {}).get("warehouse_items") or {}).keys())
    for tier in rules["weekly_race_rewards"]:
        item_keys.update((tier.get("warehouse_items") or {}).keys())
    for item_map in (rules["member_dividend_pools"].get("top_member_bonus_items") or {}).values():
        if isinstance(item_map, dict):
            item_keys.update(item_map.keys())

    for key in sorted(guest_keys):
        GuestTemplate.objects.get_or_create(
            key=key,
            defaults={
                "name": f"首领护卫-{key}",
                "archetype": "military",
                "rarity": "purple",
                "base_attack": 120,
                "base_intellect": 100,
                "base_defense": 110,
                "base_agility": 90,
                "base_luck": 60,
                "base_hp": 1800,
            },
        )
    for key in sorted(item_keys):
        ItemTemplate.objects.get_or_create(
            key=key,
            defaults={
                "name": f"秘宝-{key}",
                "effect_type": ItemTemplate.EffectType.TOOL,
            },
        )
    player_troop_tpl = None
    for key in sorted(troop_keys):
        tpl, _ = TroopTemplate.objects.get_or_create(
            key=key,
            defaults={
                "name": f"护院-{key}",
                "base_attack": 25,
                "base_defense": 20,
                "base_hp": 90,
                "speed_bonus": 10,
            },
        )
        if key == "dao_ke":
            player_troop_tpl = tpl

    cache.clear()
    assert player_troop_tpl is not None
    return player_troop_tpl


def _create_boss_guests(manor, *, count: int, prefix: str) -> list[Guest]:
    tpl, _ = GuestTemplate.objects.get_or_create(
        key=f"guild_boss_attacker_{prefix}",
        defaults={
            "name": f"讨伐猛将-{prefix}",
            "archetype": "military",
            "rarity": "orange",
            "base_attack": 260,
            "base_intellect": 180,
            "base_defense": 210,
            "base_agility": 190,
            "base_luck": 100,
            "base_hp": 4000,
        },
    )
    result = []
    for idx in range(count):
        result.append(
            Guest.objects.create(
                manor=manor,
                template=tpl,
                custom_name=f"{prefix}将{idx + 1}",
                level=110,
                force=2600,
                intellect=1600,
                defense_stat=1900,
                agility=1800,
                luck=600,
            )
        )
    cache.clear()
    return result


def test_guild_weekly_boss_yaml_integrity() -> None:
    rules = load_guild_weekly_boss_rules()
    bosses = rules["bosses"]
    assert len(bosses) == 3

    all_guests, all_skills, all_troops, all_items = _load_all_reference_keys()

    for boss in bosses:
        stages = boss["stages"]
        assert [int(s["stage"]) for s in stages] == [1, 2, 3]
        for st in stages:
            for g in st.get("guests") or []:
                assert g["key"] in all_guests, f"missing guest {g['key']!r} in {boss['key']}"
                for sk in g.get("skills") or []:
                    assert sk in all_skills, f"missing skill {sk!r} in {boss['key']}"
            for tk in (st.get("troops") or {}).keys():
                assert tk in all_troops, f"missing troop {tk!r} in {boss['key']}"

    for clear_cfg in rules["stage_clear_rewards"].values():
        for ik in ((clear_cfg or {}).get("warehouse_items") or {}).keys():
            assert ik in all_items, f"missing warehouse item {ik!r}"
    for tier in rules["weekly_race_rewards"]:
        for ik in (tier.get("warehouse_items") or {}).keys():
            assert ik in all_items, f"missing race reward item {ik!r}"
    for item_map in (rules["member_dividend_pools"].get("top_member_bonus_items") or {}).values():
        if isinstance(item_map, dict):
            for ik in item_map.keys():
                assert ik in all_items, f"missing top bonus item {ik!r}"


def test_guild_weekly_boss_daily_limit_guest_lock_and_troop_casualties(django_user_model) -> None:
    troop_tpl = _seed_weekly_boss_templates()
    u1 = django_user_model.objects.create_user(username="gwb_m1", password="pass12345")
    manor1 = ensure_manor(u1)
    guild = Guild.objects.create(name="讨伐测试帮", founder=u1, is_active=True)
    m1 = GuildMember.objects.create(guild=guild, user=u1, position="leader", is_active=True)

    guests = _create_boss_guests(manor1, count=4, prefix="m1")
    PlayerTroop.objects.create(manor=manor1, troop_template=troop_tpl, count=5000)

    now = timezone.now()
    # 超出带兵上限应拒绝
    with pytest.raises(GuildValidationError):
        execute_weekly_boss_attack(
            member=m1,
            guest_ids=[guests[0].pk],
            troop_loadout={troop_tpl.key: 5000},
            now=now,
        )

    # 第 1 刀携带 100 护院：护院与门客均产生真实战损
    hp_before_0 = guests[0].current_hp
    hp_before_1 = guests[1].current_hp
    atk1 = execute_weekly_boss_attack(
        member=m1,
        guest_ids=[guests[0].pk, guests[1].pk],
        troop_loadout={troop_tpl.key: 100},
        now=now,
    )
    assert atk1.damage_dealt >= 0
    assert atk1.contribution_reward >= 150
    assert atk1.silver_reward >= 25000

    guests[0].refresh_from_db()
    guests[1].refresh_from_db()
    assert guests[0].current_hp < hp_before_0 or guests[1].current_hp < hp_before_1

    pt = PlayerTroop.objects.get(manor=manor1, troop_template=troop_tpl)
    lost_count = int(atk1.troops_lost.get(troop_tpl.key, 0))
    assert 0 <= lost_count <= 100
    assert pt.count == 5000 - lost_count

    # 同日复用第 1 刀门客应报错
    with pytest.raises(GuildValidationError):
        execute_weekly_boss_attack(member=m1, guest_ids=[guests[0].pk], now=now)

    # 使用未锁定门客打第 2 刀成功
    atk2 = execute_weekly_boss_attack(member=m1, guest_ids=[guests[2].pk, guests[3].pk], now=now)
    assert atk2.stage_number == 1

    # 同日第 3 刀超出上限应报错
    with pytest.raises(GuildValidationError):
        execute_weekly_boss_attack(member=m1, guest_ids=[guests[2].pk], now=now)

    # 明日重置后原门客解锁（若重伤需先疗伤）且可继续出刀
    if guests[0].status == GuestStatus.INJURED:
        guests[0].restore_full_hp()
    tomorrow = now + timedelta(days=1)
    atk_next_day = execute_weekly_boss_attack(member=m1, guest_ids=[guests[0].pk], now=tomorrow)
    assert atk_next_day.attack_date == timezone.localtime(tomorrow).date()


def test_guild_weekly_boss_real_guest_injury_and_status_validation(django_user_model) -> None:
    _seed_weekly_boss_templates()
    u1 = django_user_model.objects.create_user(username="gwb_inj_u1", password="pass12345")
    u2 = django_user_model.objects.create_user(username="gwb_inj_u2", password="pass12345")
    manor1 = ensure_manor(u1)
    manor2 = ensure_manor(u2)
    guild = Guild.objects.create(name="重伤校验帮", founder=u1, is_active=True)
    m1 = GuildMember.objects.create(guild=guild, user=u1, position="leader", is_active=True)

    weak_tpl, _ = GuestTemplate.objects.get_or_create(
        key="guild_boss_weak_guest",
        defaults={
            "name": "脆皮门客",
            "archetype": "military",
            "rarity": "gray",
            "base_attack": 10,
            "base_intellect": 10,
            "base_defense": 10,
            "base_agility": 10,
            "base_luck": 10,
            "base_hp": 100,
        },
    )
    weak_guest = Guest.objects.create(
        manor=manor1,
        template=weak_tpl,
        custom_name="脆皮甲",
        level=1,
        force=10,
        intellect=10,
        defense_stat=10,
        agility=10,
        luck=10,
        current_hp=10,
    )
    busy_guest, raid_guest = _create_boss_guests(manor1, count=2, prefix="inj")

    now = timezone.now()
    execute_weekly_boss_attack(member=m1, guest_ids=[weak_guest.pk], now=now)
    weak_guest.refresh_from_db()
    assert weak_guest.status == GuestStatus.INJURED
    assert weak_guest.current_hp == 1

    # 次日解除同日锁定后，重伤门客仍不可出战
    tomorrow = now + timedelta(days=1)
    with pytest.raises(GuildValidationError, match="重伤"):
        execute_weekly_boss_attack(member=m1, guest_ids=[weak_guest.pk], now=tomorrow)

    # 非空闲门客不可出战
    busy_guest.status = GuestStatus.DEPLOYED
    busy_guest.save(update_fields=["status"])
    with pytest.raises(GuildValidationError, match="非空闲"):
        execute_weekly_boss_attack(member=m1, guest_ids=[busy_guest.pk], now=tomorrow)

    # 踢馆队伍中的门客不可出战
    raid_run = RaidRun.objects.create(
        attacker=manor1,
        defender=manor2,
        status=RaidRun.Status.MARCHING,
        battle_at=now + timedelta(minutes=5),
        return_at=now + timedelta(minutes=10),
    )
    raid_run.guests.add(raid_guest)
    with pytest.raises(GuildValidationError, match="踢馆"):
        execute_weekly_boss_attack(member=m1, guest_ids=[raid_guest.pk], now=tomorrow)


def test_guild_weekly_boss_three_stage_clear_settlement_and_report_visibility(django_user_model) -> None:
    troop_tpl = _seed_weekly_boss_templates()
    u1 = django_user_model.objects.create_user(username="gwb_s1", password="pass12345")
    u2 = django_user_model.objects.create_user(username="gwb_s2", password="pass12345")
    outsider = django_user_model.objects.create_user(username="gwb_out", password="pass12345")
    m1_manor = ensure_manor(u1)
    m2_manor = ensure_manor(u2)
    ensure_manor(outsider)
    PlayerTroop.objects.create(manor=m2_manor, troop_template=troop_tpl, count=500)

    guild = Guild.objects.create(name="破阵帮", founder=u1, is_active=True)
    m1 = GuildMember.objects.create(guild=guild, user=u1, position="leader", is_active=True)
    m2 = GuildMember.objects.create(guild=guild, user=u2, position="member", is_active=True)

    g1 = _create_boss_guests(m1_manor, count=3, prefix="s1")
    g2 = _create_boss_guests(m2_manor, count=3, prefix="s2")

    now = timezone.now()
    instance = get_or_create_guild_weekly_boss_instance(guild, now=now)

    # 调低各阶段剩余血量验证三阶段顺次破阶与秘库入库
    instance.stage_remaining_hp = 1
    instance.save(update_fields=["stage_remaining_hp"])
    atk_s1 = execute_weekly_boss_attack(member=m1, guest_ids=[g1[0].pk], now=now)
    assert atk_s1.killed_stage is True

    instance.refresh_from_db()
    assert instance.cleared_stages == 1
    assert instance.current_stage == 2

    # 二阶段禁止携带护院
    with pytest.raises(GuildValidationError):
        execute_weekly_boss_attack(
            member=m2,
            guest_ids=[g2[0].pk],
            troop_loadout={troop_tpl.key: 50},
            now=now,
        )

    instance.stage_remaining_hp = 1
    instance.save(update_fields=["stage_remaining_hp"])
    atk_s2 = execute_weekly_boss_attack(member=m2, guest_ids=[g2[0].pk], now=now)
    assert atk_s2.killed_stage is True

    instance.refresh_from_db()
    assert instance.cleared_stages == 2
    assert instance.current_stage == 3

    instance.stage_remaining_hp = 1
    instance.save(update_fields=["stage_remaining_hp"])
    atk_s3 = execute_weekly_boss_attack(member=m1, guest_ids=[g1[1].pk], now=now)
    assert atk_s3.killed_stage is True

    instance.refresh_from_db()
    assert instance.cleared_stages == 3
    assert instance.cleared_at is not None

    # 三阶段总计入库红宝石 20 + 30 + 50 = 100，破阵奖励不再掉落蓝转紫丸子
    ruby_wh = GuildWarehouse.objects.get(guild=guild, item_key="red_ruby")
    assert ruby_wh.quantity == 100
    assert not GuildWarehouse.objects.filter(guild=guild, item_key="blue_to_purple_pill").exists()

    # 全击破后不可再打
    with pytest.raises(GuildValidationError):
        execute_weekly_boss_attack(member=m2, guest_ids=[g2[1].pk], now=now)

    # 战报可见性：同帮成员 u2 可查看 u1 的战报，外人 outsider 看不到
    assert atk_s1.battle_report_id is not None
    report_url = reverse("battle:report_detail", args=[atk_s1.battle_report_id])
    c_member = Client()
    c_member.force_login(u2)
    assert c_member.get(report_url).status_code == 200

    c_out = Client()
    c_out.force_login(outsider)
    assert c_out.get(report_url).status_code == 404

    # 跨周结算：竞速奖 + 帮内分红（含幂等性校验）
    cycle = get_or_create_active_weekly_boss_cycle(now=now)
    cycle.ends_at = now - timedelta(minutes=5)
    cycle.save(update_fields=["ends_at"])

    coins_before = int(m1_manor.arena_coins)
    settled = settle_due_weekly_boss_cycles(now=now)
    assert settled == 1
    cycle.refresh_from_db()
    assert cycle.status == GuildWeeklyBossCycle.Status.SETTLED

    m1_manor.refresh_from_db()
    assert m1_manor.arena_coins > coins_before
    assert Message.objects.filter(manor=m1_manor, kind=Message.Kind.REWARD, title__contains="周结分红").count() == 1
    assert settle_due_weekly_boss_cycles(now=now) == 0


def test_guild_weekly_boss_views_get_and_post(django_user_model, django_capture_on_commit_callbacks) -> None:
    _seed_weekly_boss_templates()
    u1 = django_user_model.objects.create_user(username="gwb_view", password="pass12345")
    manor = ensure_manor(u1)
    guild = Guild.objects.create(name="视图帮", founder=u1, is_active=True)
    GuildMember.objects.create(guild=guild, user=u1, position="leader", is_active=True)
    guests = _create_boss_guests(manor, count=2, prefix="view")
    guests[1].status = GuestStatus.INJURED
    guests[1].current_hp = 1
    guests[1].save(update_fields=["status", "current_hp"])

    client = Client()
    client.force_login(u1)

    resp_get = client.get(reverse("guilds:weekly_boss"))
    assert resp_get.status_code == 200
    body = resp_get.content.decode()
    assert "周常讨伐" in body
    assert "周常讨伐 ·" not in body
    assert "今日剩余" not in body
    assert "出征（2/2）" in body
    assert "出刀讨伐首领" not in body
    assert "static/js/guild-weekly-boss.js" in body
    assert "零伤势" not in body
    assert "真实战损" in body
    assert 'data-unavailable="1"' in body
    assert "重伤中" in body
    assert "近期讨伐战报" not in body
    assert "全服前三" in body
    assert "第 1 名" in body
    assert "第 2 名" in body
    assert "第 3 名" in body

    with django_capture_on_commit_callbacks(execute=True):
        resp_post = client.post(
            reverse("guilds:weekly_boss_attack"),
            {"guest_ids": [str(guests[0].pk)]},
        )
    assert resp_post.status_code == 302
    atk = GuildWeeklyBossAttack.objects.get(user=u1)
    mail = Message.objects.filter(
        manor=manor,
        kind=Message.Kind.BATTLE,
        battle_report_id=atk.battle_report_id,
    ).first()
    assert mail is not None
    assert "帮会周常讨伐战报" in mail.title
    assert "有效伤害" in mail.body


def test_guild_weekly_boss_race_rewards_top3_warehouse_only(django_user_model) -> None:
    _seed_weekly_boss_templates()
    now = timezone.now()
    guilds_list = []
    for idx in range(1, 5):
        u = django_user_model.objects.create_user(username=f"gwb_top_{idx}", password="pass12345")
        ensure_manor(u)
        g = Guild.objects.create(name=f"竞速帮{idx}", founder=u, is_active=True)
        m = GuildMember.objects.create(guild=g, user=u, position="leader", is_active=True)
        guest = _create_boss_guests(u.manor, count=1, prefix=f"top{idx}")[0]
        inst = get_or_create_guild_weekly_boss_instance(g, now=now)
        execute_weekly_boss_attack(member=m, guest_ids=[guest.pk], now=now)
        inst.refresh_from_db()
        inst.cleared_stages = 1
        inst.total_damage_dealt = (5 - idx) * 1000000
        inst.save(update_fields=["cleared_stages", "total_damage_dealt"])
        guilds_list.append(g)

    cycle = get_or_create_active_weekly_boss_cycle(now=now)
    cycle.ends_at = now - timedelta(minutes=5)
    cycle.save(update_fields=["ends_at"])

    assert settle_due_weekly_boss_cycles(now=now) == 1
    assert GuildWarehouse.objects.filter(guild=guilds_list[0], item_key="red_ruby", quantity=60).exists()
    assert GuildWarehouse.objects.filter(
        guild=guilds_list[0], item_key="soul_container", quantity=1, contribution_cost=5000
    ).exists()
    assert not GuildWarehouse.objects.filter(guild=guilds_list[0], item_key="guild_boss_relic_chest").exists()
    assert not GuildWarehouse.objects.filter(guild=guilds_list[0], item_key="blue_to_purple_pill").exists()
    assert GuildWarehouse.objects.filter(guild=guilds_list[1], item_key="red_ruby", quantity=45).exists()
    assert GuildWarehouse.objects.filter(
        guild=guilds_list[1], item_key="xisuidan", quantity=2, contribution_cost=3000
    ).exists()
    assert not GuildWarehouse.objects.filter(guild=guilds_list[1], item_key="guild_boss_relic_chest").exists()
    assert not GuildWarehouse.objects.filter(guild=guilds_list[1], item_key="guild_mechanism_blueprint_box_5").exists()
    assert GuildWarehouse.objects.filter(guild=guilds_list[2], item_key="red_ruby", quantity=30).exists()
    assert GuildWarehouse.objects.filter(
        guild=guilds_list[2], item_key="xisuidan", quantity=1, contribution_cost=3000
    ).exists()
    assert not GuildWarehouse.objects.filter(guild=guilds_list[2], item_key="guild_boss_relic_chest").exists()
    assert not GuildWarehouse.objects.filter(guild=guilds_list[2], item_key="guild_mechanism_blueprint_box_4").exists()
    # 第 4 名不发放全服竞速仓库奖励
    assert not GuildWarehouse.objects.filter(guild=guilds_list[3]).exists()
    # 帮内成员输出前三同样不再发放黑风秘藏匣，仅保留养成道具
    rank1_mail = Message.objects.get(
        manor=guilds_list[0].founder.manor, kind=Message.Kind.REWARD, title__contains="周结分红"
    )
    assert rank1_mail.attachments.get("bound_items") == {"xisuidan": 1}
    assert "guild_boss_relic_chest" not in (rank1_mail.attachments.get("bound_items") or {})


def test_guild_weekly_boss_yaml_fallback_for_missing_item_templates(django_user_model) -> None:
    _seed_weekly_boss_templates()
    ItemTemplate.objects.filter(key__in=("soul_container", "xisuidan")).delete()
    cache.clear()

    names = resolve_item_display_names_by_keys(["soul_container", "xisuidan"])
    assert names["soul_container"] == "灵魂容器"
    assert names["xisuidan"] == "洗髓丹"

    now = timezone.now()
    users = [django_user_model.objects.create_user(username=f"gwb_fb_{idx}", password="pass12345") for idx in (1, 2)]
    for u in users:
        ensure_manor(u)
    guild1 = Guild.objects.create(name="回退榜一帮", founder=users[0], is_active=True)
    guild2 = Guild.objects.create(name="回退榜二帮", founder=users[1], is_active=True)
    m1 = GuildMember.objects.create(guild=guild1, user=users[0], position="leader", is_active=True)
    m2 = GuildMember.objects.create(guild=guild2, user=users[1], position="leader", is_active=True)
    g1 = _create_boss_guests(users[0].manor, count=1, prefix="fb1")
    g2 = _create_boss_guests(users[1].manor, count=1, prefix="fb2")

    inst1 = get_or_create_guild_weekly_boss_instance(guild1, now=now)
    inst1.cleared_stages = 2
    inst1.save(update_fields=["cleared_stages"])
    execute_weekly_boss_attack(member=m1, guest_ids=[g1[0].pk], now=now)

    inst2 = get_or_create_guild_weekly_boss_instance(guild2, now=now)
    inst2.cleared_stages = 1
    inst2.save(update_fields=["cleared_stages"])
    execute_weekly_boss_attack(member=m2, guest_ids=[g2[0].pk], now=now)

    # 强制令 guild1 排名第 1、guild2 排名第 2，触发仓库奖励 soul_container / xisuidan 自动物化与入库
    inst1.total_damage_dealt = 9999999
    inst1.cleared_stages = 2
    inst1.save(update_fields=["total_damage_dealt", "cleared_stages"])
    inst2.total_damage_dealt = 1000
    inst2.cleared_stages = 1
    inst2.save(update_fields=["total_damage_dealt", "cleared_stages"])

    cycle = get_or_create_active_weekly_boss_cycle(now=now)
    cycle.ends_at = now - timedelta(minutes=5)
    cycle.save(update_fields=["ends_at"])

    assert settle_due_weekly_boss_cycles(now=now) == 1
    assert ItemTemplate.objects.filter(key="soul_container").exists()
    assert ItemTemplate.objects.filter(key="xisuidan").exists()
    assert GuildWarehouse.objects.filter(
        guild=guild1, item_key="soul_container", quantity=1, contribution_cost=5000
    ).exists()
    assert GuildWarehouse.objects.filter(guild=guild2, item_key="xisuidan", quantity=2, contribution_cost=3000).exists()

    client = Client()
    client.force_login(users[0])
    resp = client.get(reverse("guilds:weekly_boss"))
    assert resp.status_code == 200
    body = resp.content.decode("utf-8")
    assert "灵魂容器×1" in body
    assert "洗髓丹×2" in body
    assert "洗髓丹×1" in body
    assert "guild_mechanism_blueprint_box_" not in body
    assert "帮会机关兽图纸宝箱" not in body
    assert "蓝转紫丸子" not in body


def test_stage3_clear_reward_migration_cleans_active_cycle_snapshot_idempotently() -> None:
    from importlib import import_module
    from types import SimpleNamespace

    from django.apps import apps
    from django.db import connection

    migration = import_module("guilds.migrations.0043_remove_weekly_boss_stage3_pill_reward")
    now = timezone.now()
    active_cycle = GuildWeeklyBossCycle.objects.create(
        week_key="2099-W01",
        boss_key="blackwind_trilogy",
        boss_name="黑风铁壁·三关总攻",
        starts_at=now,
        ends_at=now + timedelta(days=7),
        status=GuildWeeklyBossCycle.Status.ACTIVE,
        rules_snapshot={
            "stage_clear_rewards": {
                "1": {"guild_red_ruby": 20},
                "2": {"guild_red_ruby": 30},
                "3": {
                    "guild_red_ruby": 50,
                    "warehouse_items": {"blue_to_purple_pill": {"quantity": 1, "contribution_cost": 10000}},
                },
            },
            "weekly_race_rewards": [
                {
                    "min_rank": 1,
                    "max_rank": 1,
                    "guild_red_ruby": 60,
                    "warehouse_items": {"blue_to_purple_pill": {"quantity": 1, "contribution_cost": 10000}},
                }
            ],
        },
    )

    for _ in range(2):
        migration.remove_stage3_pill_from_active_cycles(apps, SimpleNamespace(connection=connection))
        active_cycle.refresh_from_db()
        assert active_cycle.rules_snapshot["stage_clear_rewards"]["3"] == {"guild_red_ruby": 50}
        assert "blue_to_purple_pill" in active_cycle.rules_snapshot["weekly_race_rewards"][0]["warehouse_items"]


def test_0044_sync_weekly_boss_tuning_and_top3_race_rewards_idempotently(django_user_model) -> None:
    from importlib import import_module
    from types import SimpleNamespace

    from django.apps import apps
    from django.db import connection

    from guilds.models import GuildWeeklyBossInstance

    migration = import_module("guilds.migrations.0044_sync_weekly_boss_tuning_and_top3_race_rewards")
    u1 = django_user_model.objects.create_user(username="gwb_mig44", password="pass12345")
    ensure_manor(u1)
    guild = Guild.objects.create(name="迁移测试帮", founder=u1, is_active=True)

    now = timezone.now()
    active_cycle = GuildWeeklyBossCycle.objects.create(
        week_key="2099-W02",
        boss_key="blackwind_trilogy",
        boss_name="黑风铁壁·三关总攻",
        starts_at=now,
        ends_at=now + timedelta(days=7),
        status=GuildWeeklyBossCycle.Status.ACTIVE,
        rules_snapshot={"weekly_race_rewards": [{"min_rank": 4, "max_rank": 10}]},
    )
    inst = GuildWeeklyBossInstance.objects.create(
        cycle=active_cycle,
        guild=guild,
        current_stage=1,
        cleared_stages=0,
        stage_max_hp=3600000,
        stage_remaining_hp=3100000,
        total_damage_dealt=500000,
    )

    for _ in range(2):
        migration.sync_active_weekly_boss_cycles(apps, SimpleNamespace(connection=connection))
        active_cycle.refresh_from_db()
        inst.refresh_from_db()
        race_rewards = active_cycle.rules_snapshot["weekly_race_rewards"]
        assert [(r["min_rank"], r["max_rank"]) for r in race_rewards] == [(1, 1), (2, 2), (3, 3)]
        assert inst.stage_max_hp == 8000000
        assert inst.stage_remaining_hp == 7500000


def test_0045_sync_weekly_boss_race_rewards_idempotently() -> None:
    from importlib import import_module
    from types import SimpleNamespace

    from django.apps import apps
    from django.db import connection

    migration = import_module("guilds.migrations.0045_sync_weekly_boss_race_rewards")
    now = timezone.now()
    legacy_race_rewards = [
        {
            "min_rank": 1,
            "max_rank": 1,
            "min_cleared_stages": 1,
            "guild_red_ruby": 60,
            "warehouse_items": {"blue_to_purple_pill": {"quantity": 1, "contribution_cost": 10000}},
        },
        {
            "min_rank": 2,
            "max_rank": 2,
            "min_cleared_stages": 1,
            "guild_red_ruby": 45,
            "warehouse_items": {"guild_mechanism_blueprint_box_5": {"quantity": 1, "contribution_cost": 4000}},
        },
        {
            "min_rank": 3,
            "max_rank": 3,
            "min_cleared_stages": 1,
            "guild_red_ruby": 30,
            "warehouse_items": {"guild_mechanism_blueprint_box_4": {"quantity": 1, "contribution_cost": 2500}},
        },
    ]
    active_cycle = GuildWeeklyBossCycle.objects.create(
        week_key="2099-W03",
        boss_key="blackwind_trilogy",
        boss_name="黑风铁壁·三关总攻",
        starts_at=now,
        ends_at=now + timedelta(days=7),
        status=GuildWeeklyBossCycle.Status.ACTIVE,
        rules_snapshot={
            "weekly_race_rewards": legacy_race_rewards,
            "stage_clear_rewards": {"1": {"guild_red_ruby": 20}},
        },
    )
    settled_cycle = GuildWeeklyBossCycle.objects.create(
        week_key="2099-W02-settled",
        boss_key="blackwind_trilogy",
        boss_name="黑风铁壁·三关总攻",
        starts_at=now - timedelta(days=7),
        ends_at=now,
        status=GuildWeeklyBossCycle.Status.SETTLED,
        rules_snapshot={"weekly_race_rewards": legacy_race_rewards},
    )

    for _ in range(2):
        migration.sync_active_weekly_boss_race_rewards(apps, SimpleNamespace(connection=connection))
        active_cycle.refresh_from_db()
        settled_cycle.refresh_from_db()
        race_rewards = active_cycle.rules_snapshot["weekly_race_rewards"]
        assert [r["warehouse_items"] for r in race_rewards] == [
            {"soul_container": {"quantity": 1, "contribution_cost": 5000}},
            {"xisuidan": {"quantity": 2, "contribution_cost": 3000}},
            {"xisuidan": {"quantity": 1, "contribution_cost": 3000}},
        ]
        assert active_cycle.rules_snapshot["stage_clear_rewards"] == {"1": {"guild_red_ruby": 20}}
        assert settled_cycle.rules_snapshot["weekly_race_rewards"] == legacy_race_rewards


@pytest.mark.django_db(transaction=True)
def test_weekly_boss_settlement_resumes_idempotently_across_per_guild_crash_and_dedups_hopper(
    django_user_model, monkeypatch
) -> None:
    from guilds.models import GuildWeeklyBossInstance
    from guilds.services import weekly_boss as weekly_boss_service

    _seed_weekly_boss_templates()
    now = timezone.now()
    u1 = django_user_model.objects.create_user(username="gwb_res_u1", password="pass12345")
    u2 = django_user_model.objects.create_user(username="gwb_res_u2", password="pass12345")
    m1_manor = ensure_manor(u1)
    m2_manor = ensure_manor(u2)

    g1 = Guild.objects.create(name="续算榜一帮", founder=u1, is_active=True)
    g2 = Guild.objects.create(name="续算榜二帮", founder=u2, is_active=True)
    member1 = GuildMember.objects.create(guild=g1, user=u1, position="leader", is_active=True)
    member2 = GuildMember.objects.create(guild=g2, user=u2, position="leader", is_active=True)

    cycle = get_or_create_active_weekly_boss_cycle(now=now)
    inst1 = GuildWeeklyBossInstance.objects.create(
        cycle=cycle, guild=g1, cleared_stages=2, total_damage_dealt=500000, stage_max_hp=100, stage_remaining_hp=50
    )
    inst2 = GuildWeeklyBossInstance.objects.create(
        cycle=cycle, guild=g2, cleared_stages=1, total_damage_dealt=300000, stage_max_hp=100, stage_remaining_hp=50
    )
    today = timezone.localdate()
    # u1 同时在榜一与榜二出刀（模拟换帮），u2 仅在榜二出刀
    GuildWeeklyBossAttack.objects.create(
        instance=inst1, member=member1, user=u1, manor=m1_manor, attack_date=today, stage_number=1, damage_dealt=500000
    )
    GuildWeeklyBossAttack.objects.create(
        instance=inst2, member=None, user=u1, manor=m1_manor, attack_date=today, stage_number=1, damage_dealt=200000
    )
    GuildWeeklyBossAttack.objects.create(
        instance=inst2, member=member2, user=u2, manor=m2_manor, attack_date=today, stage_number=1, damage_dealt=100000
    )
    cycle.ends_at = now - timedelta(minutes=1)
    cycle.save(update_fields=["ends_at"])

    real_settle_instance = weekly_boss_service._settle_weekly_boss_instance_atomic
    fail_once = {"done": False}

    def flaky_settle_instance(**kwargs):
        if kwargs["guild_id"] == g2.pk and not fail_once["done"]:
            fail_once["done"] = True
            raise RuntimeError("simulated worker crash on rank 2")
        return real_settle_instance(**kwargs)

    monkeypatch.setattr(weekly_boss_service, "_settle_weekly_boss_instance_atomic", flaky_settle_instance)

    with pytest.raises(RuntimeError, match="simulated worker crash"):
        settle_due_weekly_boss_cycles(now=now)

    # 榜一已提交完成且不回滚，周期保持 ACTIVE 以便续算
    cycle.refresh_from_db()
    inst1.refresh_from_db()
    inst2.refresh_from_db()
    assert cycle.status == GuildWeeklyBossCycle.Status.ACTIVE
    assert (inst1.final_rank, inst1.dividend_settled) == (1, True)
    assert (inst2.final_rank, inst2.dividend_settled) == (2, False)
    u1_coins_after_first = int(m1_manor.__class__.objects.get(pk=m1_manor.pk).arena_coins)
    g1_ruby_after_first = GuildWarehouse.objects.get(guild=g1, item_key="red_ruby").quantity

    # 续算完成榜二：榜一不重复发奖，u1 不重复领分红，u2 正常领分红，周期转 SETTLED
    assert settle_due_weekly_boss_cycles(now=now) == 1
    cycle.refresh_from_db()
    inst2.refresh_from_db()
    m1_manor.refresh_from_db()
    m2_manor.refresh_from_db()
    assert cycle.status == GuildWeeklyBossCycle.Status.SETTLED
    assert (inst2.final_rank, inst2.dividend_settled) == (2, True)
    assert GuildWarehouse.objects.get(guild=g1, item_key="red_ruby").quantity == g1_ruby_after_first
    assert GuildWarehouse.objects.get(guild=g2, item_key="red_ruby").quantity == 45
    assert m1_manor.arena_coins == u1_coins_after_first
    assert Message.objects.filter(manor=m1_manor, kind=Message.Kind.REWARD, title__contains="周结分红").count() == 1
    assert Message.objects.filter(manor=m2_manor, kind=Message.Kind.REWARD, title__contains="周结分红").count() == 1
    assert m2_manor.arena_coins > 0


def test_weekly_boss_settlement_locks_manor_guild_instance_in_order(django_user_model, monkeypatch) -> None:
    from gameplay.models import Manor
    from guilds.models import GuildWeeklyBossInstance

    _seed_weekly_boss_templates()
    now = timezone.now()
    u1 = django_user_model.objects.create_user(username="gwb_lock_u1", password="pass12345")
    u2 = django_user_model.objects.create_user(username="gwb_lock_u2", password="pass12345")
    m1_manor = ensure_manor(u1)
    m2_manor = ensure_manor(u2)
    guild = Guild.objects.create(name="锁序帮", founder=u1, is_active=True)
    mem1 = GuildMember.objects.create(guild=guild, user=u1, position="leader", is_active=True)
    mem2 = GuildMember.objects.create(guild=guild, user=u2, position="member", is_active=True)
    cycle = get_or_create_active_weekly_boss_cycle(now=now)
    inst = GuildWeeklyBossInstance.objects.create(
        cycle=cycle, guild=guild, cleared_stages=1, total_damage_dealt=100, stage_max_hp=100, stage_remaining_hp=50
    )
    today = timezone.localdate()
    GuildWeeklyBossAttack.objects.create(
        instance=inst, member=mem2, user=u2, manor=m2_manor, attack_date=today, stage_number=1, damage_dealt=80
    )
    GuildWeeklyBossAttack.objects.create(
        instance=inst, member=mem1, user=u1, manor=m1_manor, attack_date=today, stage_number=1, damage_dealt=20
    )
    cycle.ends_at = now - timedelta(minutes=1)
    cycle.save(update_fields=["ends_at"])

    lock_events: list[str] = []
    real_manor_sfu = Manor.objects.select_for_update
    real_guild_sfu = Guild.objects.select_for_update
    real_inst_sfu = GuildWeeklyBossInstance.objects.select_for_update

    monkeypatch.setattr(
        Manor.objects,
        "select_for_update",
        lambda *a, **kw: lock_events.append("manor") or real_manor_sfu(*a, **kw),
    )
    monkeypatch.setattr(
        Guild.objects,
        "select_for_update",
        lambda *a, **kw: lock_events.append("guild") or real_guild_sfu(*a, **kw),
    )
    monkeypatch.setattr(
        GuildWeeklyBossInstance.objects,
        "select_for_update",
        lambda *a, **kw: lock_events.append("instance") or real_inst_sfu(*a, **kw),
    )

    assert settle_due_weekly_boss_cycles(now=now) == 1
    # Phase A locks instance; Phase B locks manor -> guild -> instance
    manor_idx = lock_events.index("manor")
    guild_idx = lock_events.index("guild")
    phase_b_inst_idx = lock_events.index("instance", manor_idx)
    assert manor_idx < guild_idx < phase_b_inst_idx


def test_weekly_boss_requires_stage1_clear_to_rank_while_settling_stage0_dividends(django_user_model) -> None:
    from guilds.models import GuildWeeklyBossInstance
    from guilds.services.weekly_boss import get_weekly_boss_race_top20

    _seed_weekly_boss_templates()
    now = timezone.now()
    u_ranked = django_user_model.objects.create_user(username="gwb_rank_ok", password="pass12345")
    u_unranked = django_user_model.objects.create_user(username="gwb_rank_s0", password="pass12345")
    m_ranked_manor = ensure_manor(u_ranked)
    m_unranked_manor = ensure_manor(u_unranked)

    g_ranked = Guild.objects.create(name="破一阶上榜帮", founder=u_ranked, is_active=True)
    g_unranked = Guild.objects.create(name="未破阶打酱油帮", founder=u_unranked, is_active=True)
    m_ranked = GuildMember.objects.create(guild=g_ranked, user=u_ranked, position="leader", is_active=True)
    m_unranked = GuildMember.objects.create(guild=g_unranked, user=u_unranked, position="leader", is_active=True)

    cycle = get_or_create_active_weekly_boss_cycle(now=now)
    inst_ranked = GuildWeeklyBossInstance.objects.create(
        cycle=cycle,
        guild=g_ranked,
        cleared_stages=1,
        total_damage_dealt=8_000_000,
        stage_max_hp=100,
        stage_remaining_hp=50,
    )
    inst_unranked = GuildWeeklyBossInstance.objects.create(
        cycle=cycle,
        guild=g_unranked,
        cleared_stages=0,
        total_damage_dealt=9_500_000,
        stage_max_hp=100,
        stage_remaining_hp=50,
    )
    today = timezone.localdate(now)
    GuildWeeklyBossAttack.objects.create(
        instance=inst_ranked,
        member=m_ranked,
        user=u_ranked,
        manor=m_ranked_manor,
        attack_date=today,
        stage_number=1,
        damage_dealt=8_000_000,
    )
    GuildWeeklyBossAttack.objects.create(
        instance=inst_unranked,
        member=m_unranked,
        user=u_unranked,
        manor=m_unranked_manor,
        attack_date=today,
        stage_number=1,
        damage_dealt=9_500_000,
    )

    cache.clear()
    race_top20 = get_weekly_boss_race_top20(cycle.pk)
    assert [row["guild_id"] for row in race_top20] == [g_ranked.pk]

    client = Client()
    client.force_login(u_unranked)
    resp = client.get(reverse("guilds:weekly_boss"))
    assert resp.status_code == 200
    body = resp.content.decode("utf-8")
    assert [row["guild_name"] for row in resp.context["guild_race_rows"]] == ["破一阶上榜帮"]
    assert all(not row["is_current_rank"] for row in resp.context["weekly_race_reward_rows"])
    assert "破一阶上榜帮" in body
    assert "至少击破 1 阶段方可上榜" in body
    assert "黑风秘藏匣" not in body

    cycle.ends_at = now - timedelta(minutes=1)
    cycle.save(update_fields=["ends_at"])

    coins_before_unranked = int(m_unranked_manor.arena_coins)
    assert settle_due_weekly_boss_cycles(now=now) == 1

    cycle.refresh_from_db()
    inst_ranked.refresh_from_db()
    inst_unranked.refresh_from_db()
    m_unranked_manor.refresh_from_db()

    assert cycle.status == GuildWeeklyBossCycle.Status.SETTLED
    assert (inst_ranked.final_rank, inst_ranked.dividend_settled) == (1, True)
    assert (inst_unranked.final_rank, inst_unranked.dividend_settled) == (None, True)
    assert GuildWarehouse.objects.filter(guild=g_ranked, item_key="red_ruby", quantity=60).exists()
    assert GuildWarehouse.objects.filter(guild=g_ranked, item_key="soul_container", quantity=1).exists()
    assert not GuildWarehouse.objects.filter(guild=g_ranked, item_key="guild_boss_relic_chest").exists()
    assert not GuildWarehouse.objects.filter(guild=g_unranked).exists()
    # 未破 1 阶段帮会成员仍获得 0 阶段保底分红，且邮件明示未上全服竞速榜
    assert m_unranked_manor.arena_coins > coins_before_unranked
    unranked_mail = Message.objects.get(manor=m_unranked_manor, kind=Message.Kind.REWARD, title__contains="周结分红")
    assert "未击破 1 阶段" in unranked_mail.body
    assert "bound_items" not in (unranked_mail.attachments or {})


def test_weekly_boss_stage0_only_cycle_settles_without_race_rewards(django_user_model) -> None:
    from guilds.models import GuildWeeklyBossInstance
    from guilds.services.weekly_boss import get_weekly_boss_race_top20

    _seed_weekly_boss_templates()
    now = timezone.now()
    u1 = django_user_model.objects.create_user(username="gwb_s0_only", password="pass12345")
    manor1 = ensure_manor(u1)
    guild = Guild.objects.create(name="全服零破阶帮", founder=u1, is_active=True)
    member = GuildMember.objects.create(guild=guild, user=u1, position="leader", is_active=True)

    cycle = get_or_create_active_weekly_boss_cycle(now=now)
    inst = GuildWeeklyBossInstance.objects.create(
        cycle=cycle,
        guild=guild,
        cleared_stages=0,
        total_damage_dealt=120_000,
        stage_max_hp=8_000_000,
        stage_remaining_hp=7_880_000,
    )
    GuildWeeklyBossAttack.objects.create(
        instance=inst,
        member=member,
        user=u1,
        manor=manor1,
        attack_date=timezone.localdate(now),
        stage_number=1,
        damage_dealt=120_000,
    )

    cache.clear()
    assert get_weekly_boss_race_top20(cycle.pk) == []

    cycle.ends_at = now - timedelta(minutes=1)
    cycle.save(update_fields=["ends_at"])

    assert settle_due_weekly_boss_cycles(now=now) == 1
    cycle.refresh_from_db()
    inst.refresh_from_db()
    assert cycle.status == GuildWeeklyBossCycle.Status.SETTLED
    assert (inst.final_rank, inst.dividend_settled) == (None, True)
    assert not GuildWarehouse.objects.filter(guild=guild).exists()
    assert Message.objects.filter(manor=manor1, kind=Message.Kind.REWARD, title__contains="周结分红").count() == 1
    assert settle_due_weekly_boss_cycles(now=now) == 0


def test_0054_sync_weekly_boss_remove_ranking_relic_chest_idempotently() -> None:
    from importlib import import_module
    from types import SimpleNamespace

    from django.apps import apps
    from django.db import connection

    migration = import_module("guilds.migrations.0054_sync_weekly_boss_remove_ranking_relic_chest")
    now = timezone.now()
    legacy_snapshot = {
        "weekly_race_rewards": [
            {
                "min_rank": 1,
                "max_rank": 1,
                "min_cleared_stages": 1,
                "guild_red_ruby": 60,
                "warehouse_items": {
                    "soul_container": {"quantity": 1, "contribution_cost": 5000},
                    "guild_boss_relic_chest": {"quantity": 2, "contribution_cost": 3500},
                },
            }
        ],
        "member_dividend_pools": {
            "top_member_bonus_items": {
                "1": {"xisuidan": 1, "guild_boss_relic_chest": 1},
                "2": {"experience_watermelon": 2, "guild_boss_relic_chest": 1},
                "3": {"experience_watermelon": 2, "guild_boss_relic_chest": 1},
            }
        },
        "stage_clear_rewards": {"1": {"guild_red_ruby": 20}},
    }
    active_cycle = GuildWeeklyBossCycle.objects.create(
        week_key="2099-W54",
        boss_key="blackwind_trilogy",
        boss_name="黑风铁壁·三关总攻",
        starts_at=now,
        ends_at=now + timedelta(days=7),
        status=GuildWeeklyBossCycle.Status.ACTIVE,
        rules_snapshot=legacy_snapshot,
    )
    settled_cycle = GuildWeeklyBossCycle.objects.create(
        week_key="2099-W53-settled",
        boss_key="blackwind_trilogy",
        boss_name="黑风铁壁·三关总攻",
        starts_at=now - timedelta(days=7),
        ends_at=now,
        status=GuildWeeklyBossCycle.Status.SETTLED,
        rules_snapshot=legacy_snapshot,
    )

    for _ in range(2):
        migration.sync_active_weekly_boss_remove_relic_chest(apps, SimpleNamespace(connection=connection))
        active_cycle.refresh_from_db()
        settled_cycle.refresh_from_db()
        assert [r["warehouse_items"] for r in active_cycle.rules_snapshot["weekly_race_rewards"]] == [
            {"soul_container": {"quantity": 1, "contribution_cost": 5000}},
            {"xisuidan": {"quantity": 2, "contribution_cost": 3000}},
            {"xisuidan": {"quantity": 1, "contribution_cost": 3000}},
        ]
        assert active_cycle.rules_snapshot["member_dividend_pools"]["top_member_bonus_items"] == {
            "1": {"xisuidan": 1},
            "2": {"experience_watermelon": 2},
            "3": {"experience_watermelon": 2},
        }
        assert active_cycle.rules_snapshot["stage_clear_rewards"] == {"1": {"guild_red_ruby": 20}}
        assert settled_cycle.rules_snapshot == legacy_snapshot
