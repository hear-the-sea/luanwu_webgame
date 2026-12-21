"""后端核心 Bug 修复、资产保护、被动离帮贡献继承与取消退款回归测试。"""

from __future__ import annotations

import random
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from django.utils import timezone

from battle.combatants_pkg.core import Combatant
from battle.models import TroopTemplate
from battle.random_context import CURRENT_BATTLE_ENGINE_VERSION
from battle.simulation.attack_execution import _perform_single_attack
from battle.simulation.damage_calculation import process_status_effects, status_chance_multiplier
from gameplay.constants import BuildingKeys
from gameplay.models import (
    ArenaLadderParticipant,
    Building,
    EquipmentProduction,
    HorseProduction,
    InventoryItem,
    ItemTemplate,
    JailPrisoner,
    LivestockProduction,
    Manor,
    Message,
    PlayerTechnology,
    PlayerTroop,
    RaidRun,
    SmeltingProduction,
    TroopBankStorage,
)
from gameplay.services.arena.ladder_core import (
    challenge_ladder_opponent,
    draw_ladder_candidates,
    get_or_create_active_ladder_season,
    reconcile_wending_tier_boundary,
    save_ladder_lineup,
)
from gameplay.services.arena.ladder_rules import load_arena_ladder_rules
from gameplay.services.buildings import forge as forge_service
from gameplay.services.buildings import ranch as ranch_service
from gameplay.services.buildings import smithy as smithy_service
from gameplay.services.buildings import stable as stable_service
from gameplay.services.manor import core as manor_core
from gameplay.services.manor import troop_bank
from gameplay.services.raid.combat.capture import _try_capture_losing_guest
from gameplay.services.technology import calculate_upgrade_cost, cancel_technology_upgrade, upgrade_technology
from guests.models import GearSlot, GearTemplate, Guest, GuestRarity, GuestStatus, GuestTemplate, WorldUniqueGuest
from guests.services.equipment import equip_guest
from guests.services.loyalty import process_defection_batch
from guests.services.recruitment_guests import create_guest_from_template
from guests.services.world_unique import release_world_unique_guest_after_defection
from guilds.models import Guild, GuildAnnouncement, GuildApplication, GuildMember, GuildTechnology, GuildWarehouse
from guilds.services import guild as guild_service
from guilds.services import member as member_service
from guilds.services import technology_production as production_service
from guilds.services.warehouse_config import ProductionItem
from trade.models import MarketListing
from trade.services.market_service import purchase_listing


class _FixedRng:
    def __init__(self, value: float = 0.5):
        self.value = value

    def uniform(self, a: float, b: float) -> float:
        return (a + b) / 2.0

    def random(self) -> float:
        return self.value

    def randrange(self, stop: int) -> int:
        return 0 if stop > 0 else 0

    def choice(self, seq):
        return seq[0]

    def shuffle(self, seq):
        return None


def _make_combatant(name: str, side: str, *, priority: int = 0, intellect: int = 400) -> Combatant:
    return Combatant(
        name=name,
        side=side,
        kind="guest",
        rarity="orange",
        troop_strength=0,
        attack=300,
        defense=200,
        hp=20000,
        max_hp=20000,
        agility=150,
        luck=100,
        priority=priority,
        force_attr=200,
        intellect_attr=intellect,
        defense_attr=200,
    )


def _make_basic_guest(manor: Manor, *, key: str, status: str = GuestStatus.IDLE, level: int = 20, force: int = 120):
    tpl, _ = GuestTemplate.objects.get_or_create(
        key=key,
        defaults={
            "name": f"测试门客_{key}",
            "rarity": GuestRarity.BLUE,
            "archetype": "military",
            "recruitable": True,
        },
    )
    guest = create_guest_from_template(manor=manor, template=tpl, allow_world_unique=True)
    guest.level = level
    guest.force = force
    guest.status = status
    guest.save(update_fields=["level", "force", "status"])
    return guest


# ==============================================================================
# 1. 帮会科技欠维护不吞多日冷却 + 提醒防刷屏
# ==============================================================================


@pytest.mark.django_db
def test_guild_tech_production_shortage_preserves_cooldown_and_notifies_once_daily(
    django_user_model, monkeypatch, django_capture_on_commit_callbacks
):
    leader = django_user_model.objects.create_user(username="prod_short_leader", password="pw")
    admin = django_user_model.objects.create_user(username="prod_short_admin", password="pw")
    leader_manor = manor_core.ensure_manor(leader)
    admin_manor = manor_core.ensure_manor(admin)
    guild = Guild.objects.create(name="冷却保护帮", founder=leader, is_active=True, silver=180)
    GuildMember.objects.create(guild=guild, user=leader, position="leader")
    GuildMember.objects.create(guild=guild, user=admin, position="admin")
    GuildWarehouse.objects.create(guild=guild, item_key="grain", quantity=270)

    old_ts = timezone.now() - timedelta(days=10)
    now = timezone.now()
    tech_done = GuildTechnology.objects.create(guild=guild, tech_key="tech_done", level=1, last_production_at=old_ts)
    tech_rare = GuildTechnology.objects.create(guild=guild, tech_key="tech_rare_7d", level=1, last_production_at=old_ts)

    monkeypatch.setattr(production_service, "PRODUCTION_TECH_KEYS", ("tech_done", "tech_rare_7d"))
    monkeypatch.setattr(
        production_service,
        "TECHNOLOGY_NODE_BY_KEY",
        {
            "tech_done": {"name": "日常产出", "production_interval_days": 1},
            "tech_rare_7d": {"name": "七日稀有科技", "production_interval_days": 7},
        },
    )
    monkeypatch.setattr(
        production_service,
        "get_technology_production_items",
        lambda tech_key, _level: {
            "tech_done": [ProductionItem("done_orange", 1, 3)],
            "tech_rare_7d": [ProductionItem("rare_purple", 1, 5)],
        }[tech_key],
    )
    monkeypatch.setattr(
        production_service,
        "get_item_rarity_map",
        lambda _keys: {"done_orange": "orange", "rare_purple": "purple"},
    )
    monkeypatch.setattr(production_service.random, "shuffle", lambda _items: None)

    with django_capture_on_commit_callbacks(execute=True):
        first = production_service.process_guild_technology_production(guild.pk, now=now)

    tech_done.refresh_from_db()
    tech_rare.refresh_from_db()
    assert first.produced_item_count == 1
    assert first.deferred_tech_keys == ("tech_rare_7d",)
    assert tech_done.last_production_at == now
    assert tech_rare.last_production_at == old_ts
    assert GuildAnnouncement.objects.filter(guild=guild, content__contains="七日稀有科技").count() == 1
    assert Message.objects.filter(manor=leader_manor, title="【帮会维护提醒】科技产出资源不足").count() == 1
    assert Message.objects.filter(manor=admin_manor, title="【帮会维护提醒】科技产出资源不足").count() == 1

    # 同日再次触发不应重复刷屏发送公告或管理邮件
    with django_capture_on_commit_callbacks(execute=True):
        second = production_service.process_guild_technology_production(guild.pk, now=now)

    tech_rare.refresh_from_db()
    assert second.produced_item_count == 0
    assert second.deferred_tech_keys == ("tech_rare_7d",)
    assert tech_rare.last_production_at == old_ts
    assert GuildAnnouncement.objects.filter(guild=guild, content__contains="七日稀有科技").count() == 1
    assert Message.objects.filter(manor=leader_manor, title="【帮会维护提醒】科技产出资源不足").count() == 1

    # 补足资源后，被保留冷却的 7 日科技可以正常结算产出并推进冷却
    Guild.objects.filter(pk=guild.pk).update(silver=5000)
    GuildWarehouse.objects.update_or_create(guild=guild, item_key="grain", defaults={"quantity": 5000})
    later = now + timedelta(hours=1)
    with django_capture_on_commit_callbacks(execute=True):
        third = production_service.process_guild_technology_production(guild.pk, now=later)

    tech_rare.refresh_from_db()
    assert third.produced_item_count == 1
    assert third.deferred_tech_keys == ()
    assert tech_rare.last_production_at == later
    assert GuildWarehouse.objects.get(guild=guild, item_key="rare_purple").quantity == 1


# ==============================================================================
# 2. 战斗先攻 0.7x 状态折减仅限 round_priority == -1（v13+）
# ==============================================================================


def test_status_chance_multiplier_respects_round_priority_in_v13_plus_and_keeps_legacy():
    vanguard = _make_combatant("先锋", "attacker", priority=-1)
    target = _make_combatant("目标", "defender", intellect=400)
    # 智力 400 抗控：1 - 400/2000 = 0.80
    assert status_chance_multiplier(vanguard, target, "10", round_priority=-1) == 1.0
    assert status_chance_multiplier(vanguard, target, "10", round_priority=0) == 1.0
    # v11/v12 保持历史全程折减
    assert status_chance_multiplier(vanguard, target, "11", round_priority=0) == pytest.approx(0.7 * 0.80)
    assert status_chance_multiplier(vanguard, target, "12", round_priority=0) == pytest.approx(0.7 * 0.80)
    # v13+（含当前 v17）仅先攻回合折减，普通回合不再打 7 折
    assert status_chance_multiplier(vanguard, target, "13", round_priority=-1) == pytest.approx(0.7 * 0.80)
    assert status_chance_multiplier(vanguard, target, "13", round_priority=0) == pytest.approx(0.80)
    assert status_chance_multiplier(
        vanguard, target, CURRENT_BATTLE_ENGINE_VERSION, round_priority=-1
    ) == pytest.approx(0.7 * 0.80)
    assert status_chance_multiplier(vanguard, target, CURRENT_BATTLE_ENGINE_VERSION, round_priority=0) == pytest.approx(
        0.80
    )

    stun_skill = [
        {"name": "震慑", "kind": "active", "status_effect": "stunned", "status_probability": 1.0, "status_duration": 1}
    ]
    # rng=0.65：先攻阶段 0.56 < 0.65 被抗；普通回合 0.80 > 0.65 命中
    assert (
        process_status_effects(
            vanguard,
            _make_combatant("T1", "defender", intellect=400),
            stun_skill,
            _FixedRng(0.65),
            phase="inflict",
            battle_engine_version=CURRENT_BATTLE_ENGINE_VERSION,
            round_priority=-1,
        )
        == []
    )
    assert (
        process_status_effects(
            vanguard,
            _make_combatant("T2", "defender", intellect=400),
            stun_skill,
            _FixedRng(0.65),
            phase="inflict",
            battle_engine_version=CURRENT_BATTLE_ENGINE_VERSION,
            round_priority=0,
        )
        != []
    )


def test_attack_execution_forwards_round_priority_to_process_status_effects(monkeypatch):
    seen_round_priorities: list[int | None] = []

    def _spy(actor, target, skills, rng, *, phase, damage=None, battle_engine_version="17", round_priority=None):
        if phase == "inflict":
            seen_round_priorities.append(round_priority)
        return []

    monkeypatch.setattr("battle.simulation.attack_execution.process_status_effects", _spy)
    attacker = _make_combatant("攻", "attacker", priority=-1, intellect=100)
    defender = _make_combatant("守", "defender", intellect=100)
    _perform_single_attack(
        attacker,
        [attacker],
        [defender],
        _FixedRng(0.9),
        round_priority=0,
        battle_engine_version=CURRENT_BATTLE_ENGINE_VERSION,
    )
    assert seen_round_priorities == [0]


# ==============================================================================
# 3. 天梯排位赛 3 项修复
# ==============================================================================


@pytest.mark.django_db
def test_ladder_soft_landing_reads_yaml_tier_bounds_dynamically(django_user_model):
    season = get_or_create_active_ladder_season()
    custom_rules = load_arena_ladder_rules()
    custom_rules = {
        **custom_rules,
        "tiers": [
            {**custom_rules["tiers"][0], "key": "tier_a", "min_score": 0, "order": 0},
            {**custom_rules["tiers"][1], "key": "tier_b", "min_score": 200, "order": 1},
            {**custom_rules["tiers"][2], "key": "tier_c", "min_score": 600, "order": 2},
        ],
        "tiers_by_key": {},
    }
    custom_rules["tiers_by_key"] = {t["key"]: t for t in custom_rules["tiers"]}

    me = manor_core.ensure_manor(django_user_model.objects.create_user(username="sl_me", password="pw"))
    me.prestige = 1000
    me.save(update_fields=["prestige"])
    g1 = _make_basic_guest(me, key="sl_g1")
    g2 = _make_basic_guest(me, key="sl_g2")
    save_ladder_lineup(me, side="attack", team1_guest_ids=[g1.id], team2_guest_ids=[g2.id])
    # 动态第二段位 [200, 600) 前半程上限 = 400；score=250 应触发软着陆，score=450 不再触发
    p_me = ArenaLadderParticipant.objects.create(season=season, manor=me, score=250, peak_score=250, tier_key="tier_b")

    even_m = manor_core.ensure_manor(django_user_model.objects.create_user(username="sl_even", password="pw"))
    even_m.prestige = 1000
    even_m.save(update_fields=["prestige"])
    eg1 = _make_basic_guest(even_m, key="sl_eg1", level=19, force=115)
    eg2 = _make_basic_guest(even_m, key="sl_eg2", level=19, force=115)
    save_ladder_lineup(even_m, side="defense", team1_guest_ids=[eg1.id], team2_guest_ids=[eg2.id])
    ArenaLadderParticipant.objects.create(
        season=season, manor=even_m, score=150, peak_score=150, tier_key="tier_a", is_virtual=True
    )

    whale_ids: set[int] = set()
    for i in range(12):
        wm = manor_core.ensure_manor(django_user_model.objects.create_user(username=f"sl_w_{i}", password="pw"))
        wm.prestige = 1000
        wm.save(update_fields=["prestige"])
        wg = _make_basic_guest(wm, key=f"sl_wg_{i}", level=85, force=900)
        save_ladder_lineup(wm, side="defense", team1_guest_ids=[wg.id], team2_guest_ids=[])
        ArenaLadderParticipant.objects.create(
            season=season, manor=wm, score=220 + i * 25, peak_score=220 + i * 25, tier_key="tier_b", is_virtual=True
        )
        whale_ids.add(wm.pk)

    early = draw_ladder_candidates(season, p_me, rules=custom_rules, rng=random.Random(7))
    assert even_m.pk in early

    p_me.score = 450
    p_me.save(update_fields=["score"])
    late = draw_ladder_candidates(season, p_me, rules=custom_rules, rng=random.Random(7))
    assert all(cid in whale_ids for cid in late)


@pytest.mark.django_db
def test_ladder_promotion_shield_only_consumed_on_active_attack_loss(django_user_model):
    season = get_or_create_active_ladder_season()
    now = timezone.now()
    atk_m = manor_core.ensure_manor(django_user_model.objects.create_user(username="sh_atk", password="pw"))
    def_m = manor_core.ensure_manor(django_user_model.objects.create_user(username="sh_def", password="pw"))
    for m in (atk_m, def_m):
        m.prestige = 1000
        m.action_points = 100
        m.save(update_fields=["prestige", "action_points"])

    ag = _make_basic_guest(atk_m, key="sh_ag", level=50, force=500)
    dg = _make_basic_guest(def_m, key="sh_dg", level=10, force=50)
    save_ladder_lineup(atk_m, side="attack", team1_guest_ids=[ag.id], team2_guest_ids=[])
    save_ladder_lineup(atk_m, side="defense", team1_guest_ids=[ag.id], team2_guest_ids=[])
    save_ladder_lineup(def_m, side="attack", team1_guest_ids=[dg.id], team2_guest_ids=[])
    save_ladder_lineup(def_m, side="defense", team1_guest_ids=[dg.id], team2_guest_ids=[])

    atk_p = ArenaLadderParticipant.objects.create(
        season=season,
        manor=atk_m,
        score=600,
        peak_score=600,
        tier_key="xiaowei",
        promotion_shield_remaining=2,
        candidate_manor_ids=[def_m.pk],
    )
    def_p = ArenaLadderParticipant.objects.create(
        season=season,
        manor=def_m,
        score=600,
        peak_score=600,
        tier_key="xiaowei",
        promotion_shield_remaining=2,
        candidate_manor_ids=[atk_m.pk],
    )

    # 1. atk_m 获胜，def_m 离线防守战败跌破 600：def_m 护盾绝不扣除
    res1 = challenge_ladder_opponent(atk_m, target_manor_id=def_m.pk, now=now)
    assert res1["attacker_won"] is True
    def_p.refresh_from_db()
    assert def_p.score < 600
    assert def_p.tier_key == "xiaowei"
    assert def_p.promotion_shield_remaining == 2

    # 2. def_m 主动进攻战败：应消耗 1 次护盾但保留段位
    def_p.candidate_manor_ids = [atk_m.pk]
    def_p.save(update_fields=["candidate_manor_ids"])
    res2 = challenge_ladder_opponent(def_m, target_manor_id=atk_m.pk, now=now)
    assert res2["attacker_won"] is False
    def_p.refresh_from_db()
    assert def_p.tier_key == "xiaowei"
    assert def_p.promotion_shield_remaining == 1

    # 3. 核验 atk_p 获胜不消耗自身护盾
    atk_p.refresh_from_db()
    assert atk_p.promotion_shield_remaining == 2


@pytest.mark.django_db
def test_reconcile_wending_boundary_consumes_shield_before_demoting_without_loop(django_user_model):
    season = get_or_create_active_ladder_season()
    now = timezone.now()
    expected_shield = int(load_arena_ladder_rules()["scoring"]["promotion_shield_matches"])
    participants = []
    for i in range(51):
        u = django_user_model.objects.create_user(username=f"wd_sh_{i}", password="pw")
        m = manor_core.ensure_manor(u)
        if i in (0, 50):
            m.prestige = 1000
            m.action_points = 100
            m.save(update_fields=["prestige", "action_points"])
        score = 2500 + (51 - i) * 5
        p = ArenaLadderParticipant.objects.create(
            season=season,
            manor=m,
            score=score,
            peak_score=score,
            tier_key="wending",
            peak_tier_key="wending",
            promotion_shield_remaining=2 if i in (0, 50) else 0,
        )
        participants.append(p)

    atk_p = participants[0]
    def_p = participants[50]
    ag = _make_basic_guest(atk_p.manor, key="wd_sh_ag", level=50, force=500)
    dg = _make_basic_guest(def_p.manor, key="wd_sh_dg", level=10, force=50)
    save_ladder_lineup(atk_p.manor, side="attack", team1_guest_ids=[ag.id], team2_guest_ids=[])
    save_ladder_lineup(atk_p.manor, side="defense", team1_guest_ids=[ag.id], team2_guest_ids=[])
    save_ladder_lineup(def_p.manor, side="attack", team1_guest_ids=[dg.id], team2_guest_ids=[])
    save_ladder_lineup(def_p.manor, side="defense", team1_guest_ids=[dg.id], team2_guest_ids=[])

    # 1. 重复调用边界校准：持有护盾仅保留藩王段位，绝不扣盾
    assert reconcile_wending_tier_boundary(season) == 0
    assert reconcile_wending_tier_boundary(season) == 0
    def_p.refresh_from_db()
    assert def_p.tier_key == "wending"
    assert def_p.promotion_shield_remaining == 2

    # 2. 离线防守战败（即使同时触发 Top50 边界校准）：不扣盾且保留藩王段位
    atk_p.candidate_manor_ids = [def_p.manor_id]
    atk_p.save(update_fields=["candidate_manor_ids"])
    res_def = challenge_ladder_opponent(atk_p.manor, target_manor_id=def_p.manor_id, now=now)
    assert res_def["attacker_won"] is True
    def_p.refresh_from_db()
    assert def_p.tier_key == "wending"
    assert def_p.promotion_shield_remaining == 2

    # 3. 主动进攻战败（同场触发 Top50 边界校准）：仅扣 1 次护盾，不得被二次抽干
    def_p.candidate_manor_ids = [atk_p.manor_id]
    def_p.save(update_fields=["candidate_manor_ids"])
    res_atk = challenge_ladder_opponent(def_p.manor, target_manor_id=atk_p.manor_id, now=now)
    assert res_atk["attacker_won"] is False
    def_p.refresh_from_db()
    assert def_p.tier_key == "wending"
    assert def_p.promotion_shield_remaining == 1

    # 4. 护盾为 0 时正常降为国公（fangbo），再次校准返回 0
    def_p.promotion_shield_remaining = 0
    def_p.save(update_fields=["promotion_shield_remaining"])
    assert reconcile_wending_tier_boundary(season) == 1
    def_p.refresh_from_db()
    assert def_p.tier_key == "fangbo"
    assert reconcile_wending_tier_boundary(season) == 0

    # 5. 因排名挤入 Top50 被动晋级藩王时重置晋级护盾（同时将原第 50 名无盾者降为国公）
    def_p.tier_key = "fangbo"
    def_p.peak_tier_key = "fangbo"
    def_p.score = 2900
    def_p.peak_score = 2900
    def_p.promotion_shield_remaining = 0
    def_p.save(update_fields=["tier_key", "peak_tier_key", "score", "peak_score", "promotion_shield_remaining"])
    assert reconcile_wending_tier_boundary(season) == 2
    def_p.refresh_from_db()
    participants[49].refresh_from_db()
    assert def_p.tier_key == "wending"
    assert def_p.peak_tier_key == "wending"
    assert def_p.promotion_shield_remaining == expected_shield
    assert participants[49].tier_key == "fangbo"


# ==============================================================================
# 4. 叛逃/被俘装备统一退库（归闲门客仍可被俘/叛逃）
# ==============================================================================


@pytest.mark.django_db
def test_vacation_and_world_unique_defection_and_capture_return_gear_to_warehouse(django_user_model):
    owner = manor_core.ensure_manor(django_user_model.objects.create_user(username="vac_owner", password="pw"))
    captor = manor_core.ensure_manor(django_user_model.objects.create_user(username="vac_captor", password="pw"))
    sword_tpl = ItemTemplate.objects.create(
        key="vac_return_sword",
        name="归闲退库剑",
        effect_type="equip_weapon",
        rarity="blue",
        effect_payload={"force": 12},
    )
    InventoryItem.objects.create(manor=owner, template=sword_tpl, quantity=3, bound_quantity=3)

    # A. 归闲门客仍可叛逃，且绑定装备完整退库（保留 bound_quantity）
    vac_defect_guest = _make_basic_guest(owner, key="vac_defect_g", status=GuestStatus.IDLE)
    defect_gear = equip_guest(sword_tpl.key, vac_defect_guest, slot=GearSlot.WEAPON)
    vac_defect_guest.loyalty = 1
    vac_defect_guest.status = GuestStatus.VACATION
    vac_defect_guest.save(update_fields=["loyalty", "status"])
    assert defect_gear.is_bound is True

    msgs: list[dict] = []
    assert process_defection_batch([vac_defect_guest.pk], create_message=lambda **kw: msgs.append(kw)) == 1
    assert not Guest.objects.filter(pk=vac_defect_guest.pk).exists()
    defect_gear.refresh_from_db()
    assert defect_gear.guest_id is None
    assert defect_gear.inventory_backed is True
    assert msgs and "退回仓库" in msgs[0]["body"]

    # B. 归闲门客在防守战败时仍可被俘虏，且装备退库
    vac_cap_guest = _make_basic_guest(owner, key="vac_cap_g", status=GuestStatus.IDLE)
    cap_gear = equip_guest(sword_tpl.key, vac_cap_guest, slot=GearSlot.WEAPON)
    vac_cap_guest.status = GuestStatus.VACATION
    vac_cap_guest.save(update_fields=["status"])
    run = RaidRun.objects.create(
        attacker=captor,
        defender=owner,
        status=RaidRun.Status.MARCHING,
        battle_at=timezone.now(),
        return_at=timezone.now(),
    )
    report = SimpleNamespace(winner="attacker", attacker_team=[], defender_team=[])
    payload = _try_capture_losing_guest(run, report, captor, owner, True, rng=_FixedRng(0.0))
    assert payload is not None
    assert payload["returned_gear_count"] == 1
    assert JailPrisoner.objects.filter(captor=captor, original_manor=owner).exists()
    cap_gear.refresh_from_db()
    assert cap_gear.guest_id is None
    assert cap_gear.inventory_backed is True

    # C. 全服唯一门客直接调用 release_world_unique_guest_after_defection 同样退装并回归在野
    wu_tpl = GuestTemplate.objects.create(
        key="wu_direct_defect",
        name="唯一退装测试",
        rarity=GuestRarity.ORANGE,
        archetype="military",
        recruitable=True,
        is_world_unique=True,
    )
    wu_guest = create_guest_from_template(manor=owner, template=wu_tpl, allow_world_unique=True)
    WorldUniqueGuest.objects.create(
        template=wu_tpl, status=WorldUniqueGuest.Status.SERVING, owner_manor=owner, owner_guest=wu_guest
    )
    GearTemplate.objects.get_or_create(key="vac_return_sword", defaults={"name": "归闲退库剑", "slot": GearSlot.WEAPON})
    wu_gear = equip_guest(sword_tpl.key, wu_guest, slot=GearSlot.WEAPON)
    released = release_world_unique_guest_after_defection(owner, guest_id=wu_guest.pk, template_key=wu_tpl.key)
    assert released is not None
    assert released["returned_gear_count"] == 1
    wu_gear.refresh_from_db()
    assert wu_gear.guest_id is None
    assert wu_gear.inventory_backed is True
    inv = InventoryItem.objects.get(manor=owner, template=sword_tpl)
    assert inv.quantity == 3
    assert inv.bound_quantity == 3


# ==============================================================================
# 5. 帮会主动退帮清零、被踢/解散 50% 贡献继承与防刷验证
# ==============================================================================


@pytest.mark.django_db
def test_guild_passive_exit_inherits_half_contribution_and_voluntary_leave_clears(
    django_user_model, django_capture_on_commit_callbacks
):
    gold_tpl, _ = ItemTemplate.objects.get_or_create(key="gold_bar", defaults={"name": "金条", "effect_type": "tool"})
    leader_u = django_user_model.objects.create_user(username="inh_leader", password="pw")
    passive_u = django_user_model.objects.create_user(username="inh_passive", password="pw")
    kicked_u = django_user_model.objects.create_user(username="inh_kicked", password="pw")
    left_u = django_user_model.objects.create_user(username="inh_left", password="pw")
    leader_m = manor_core.ensure_manor(leader_u)
    passive_m = manor_core.ensure_manor(passive_u)
    kicked_m = manor_core.ensure_manor(kicked_u)
    manor_core.ensure_manor(left_u)
    InventoryItem.objects.create(manor=leader_m, template=gold_tpl, quantity=20)
    InventoryItem.objects.create(manor=kicked_m, template=gold_tpl, quantity=20)

    guild_a = Guild.objects.create(name="贡献继承甲帮", founder=leader_u, is_active=True, auto_accept=True)
    guild_b = Guild.objects.create(name="贡献继承乙帮", founder=left_u, is_active=True, auto_accept=True)
    leader_mem = GuildMember.objects.create(
        guild=guild_a, user=leader_u, position="leader", current_contribution=1001, total_contribution=1200
    )
    passive_mem = GuildMember.objects.create(
        guild=guild_a, user=passive_u, position="member", current_contribution=1001, total_contribution=1200
    )
    kicked_mem = GuildMember.objects.create(
        guild=guild_a,
        user=kicked_u,
        position="member",
        current_contribution=1000,
        total_contribution=1500,
        weekly_contribution=1000,
    )
    left_mem = GuildMember.objects.create(
        guild=guild_b,
        user=left_u,
        position="member",
        current_contribution=900,
        total_contribution=900,
        pending_inherited_contribution=400,
    )

    # 1. 主动退帮：全部贡献（含待继承池）清零
    with django_capture_on_commit_callbacks(execute=True):
        member_service.leave_guild(left_mem)
    left_mem.refresh_from_db()
    assert left_mem.current_contribution == 0
    assert left_mem.total_contribution == 0
    assert left_mem.weekly_contribution == 0
    assert left_mem.pending_inherited_contribution == 0

    # 2. 被踢出帮：保留 1000 // 2 = 500，并发邮件提醒
    with django_capture_on_commit_callbacks(execute=True):
        member_service.kick_member(kicked_mem, leader_u)
    kicked_mem.refresh_from_db()
    assert kicked_mem.current_contribution == 0
    assert kicked_mem.pending_inherited_contribution == 500
    assert Message.objects.filter(manor=kicked_m, body__contains="保留 500 点").exists()

    # 跳过 24h 重入冷却后加入乙帮：自动继承 500 至 current/total（weekly 仍为 0）并清零待继承池
    old_left = timezone.now() - timedelta(days=2)
    GuildMember.objects.filter(pk=kicked_mem.pk).update(left_at=old_left)
    from guilds.models import GuildMembershipHistory

    GuildMembershipHistory.objects.filter(user=kicked_u).update(left_at=old_left)
    app = GuildApplication.objects.create(guild=guild_b, applicant=kicked_u, status="pending")
    with django_capture_on_commit_callbacks(execute=True):
        member_service.approve_application(app, None, auto=True)
    kicked_mem.refresh_from_db()
    assert kicked_mem.guild_id == guild_b.pk
    assert kicked_mem.current_contribution == 500
    assert kicked_mem.total_contribution == 500
    assert kicked_mem.weekly_contribution == 0
    assert kicked_mem.pending_inherited_contribution == 0
    assert Message.objects.filter(manor=kicked_m, body__contains="自动继承此前保留的帮会贡献 500 点").exists()

    # 3. 帮会解散：主动解散的帮主/创始人视同主动退帮不享继承；普通被动解散成员保留 1001 // 2 = 500，入新帮自动继承，再解散再减半至 250（防刷贡献）
    with django_capture_on_commit_callbacks(execute=True):
        guild_service.disband_guild(guild_a, leader_u)
    leader_mem.refresh_from_db()
    passive_mem.refresh_from_db()
    assert leader_mem.pending_inherited_contribution == 0
    assert not Message.objects.filter(manor=leader_m, body__contains="保留 500 点").exists()
    assert passive_mem.pending_inherited_contribution == 500
    assert Message.objects.filter(manor=passive_m, body__contains="保留 500 点").exists()

    GuildMembershipHistory.objects.filter(user=leader_u).update(left_at=old_left)
    with django_capture_on_commit_callbacks(execute=True):
        guild_c = guild_service.create_guild(leader_u, "重建验证帮")
    GuildMember.objects.filter(pk=passive_mem.pk).update(left_at=old_left)
    GuildMembershipHistory.objects.filter(user=passive_u).update(left_at=old_left)
    app_c = GuildApplication.objects.create(guild=guild_c, applicant=passive_u, status="pending")
    with django_capture_on_commit_callbacks(execute=True):
        member_service.approve_application(app_c, None, auto=True)
    passive_mem.refresh_from_db()
    assert passive_mem.guild_id == guild_c.pk
    assert passive_mem.current_contribution == 500
    assert passive_mem.total_contribution == 500
    assert passive_mem.pending_inherited_contribution == 0
    assert Message.objects.filter(
        manor=passive_m, title="入帮申请通过", body__contains="自动继承此前保留的帮会贡献 500 点"
    ).exists()

    guild_service.disband_guild(guild_c, leader_u)
    passive_mem.refresh_from_db()
    assert passive_mem.pending_inherited_contribution == 250


# ==============================================================================
# 6. 建筑/科技/生产取消退 80%（无声望、上限封顶、保留绑定）+ 溢出提醒邮件
# ==============================================================================


@pytest.mark.django_db
def test_building_and_technology_cancel_refund_80_percent_capped_with_zero_prestige(manor_factory, monkeypatch):
    manor, _ = manor_factory(username="cancel_80_test")
    manor.silver = 1_000_000
    manor.grain = 1_000_000
    manor.silver_capacity = 2_000_000
    manor.grain_capacity = 2_000_000
    manor.action_points = 100
    manor.prestige = 0
    manor.prestige_silver_spent = 0
    manor.save()

    monkeypatch.setattr(manor_core, "schedule_building_completion", Mock())
    monkeypatch.setattr("gameplay.services.technology.schedule_technology_completion", Mock())

    building = Building.objects.select_related("building_type").get(manor=manor, building_type__key=BuildingKeys.CITANG)
    quote = manor_core.quote_building_upgrade(manor, building)
    cost = dict(quote.resource_cost)
    refund_silver = (cost.get("silver", 0) * 8) // 10
    refund_grain = (cost.get("grain", 0) * 8) // 10

    # 反复开建→取消 3 次：每次净损 20%，行动力不退，声望始终为 0
    for _ in range(3):
        before_silver, before_grain, before_ap = manor.silver, manor.grain, manor.action_points
        manor_core.start_upgrade(building)
        assert manor_core.cancel_building_upgrade(manor, building.pk) is True
        manor.refresh_from_db()
        assert manor.silver == before_silver - cost.get("silver", 0) + refund_silver
        assert manor.grain == before_grain - cost.get("grain", 0) + refund_grain
        assert manor.action_points < before_ap
        assert manor.prestige == 0
        assert manor.prestige_silver_spent == 0

    # 银库封顶验证：接近上限时取消退款不会突破 silver_capacity
    manor.silver = manor.silver_capacity
    manor.save(update_fields=["silver"])
    building.is_upgrading = True
    building.upgrade_complete_at = timezone.now() + timedelta(minutes=10)
    building.save(update_fields=["is_upgrading", "upgrade_complete_at"])
    assert manor_core.cancel_building_upgrade(manor, building.pk) is True
    manor.refresh_from_db()
    assert manor.silver == manor.silver_capacity

    # 科技取消退 80% 银两且反复操作不产声望
    tech_cost = int(calculate_upgrade_cost("march_art", 0))
    tech_refund = (tech_cost * 8) // 10
    manor.silver = max(50_000, tech_cost * 3)
    manor.silver_capacity = max(200_000, tech_cost * 5)
    manor.save(update_fields=["silver", "silver_capacity"])
    for _ in range(2):
        before_silver = manor.silver
        upgrade_technology(manor, "march_art")
        assert cancel_technology_upgrade(manor, "march_art") is True
        manor.refresh_from_db()
        assert manor.silver == before_silver - tech_cost + tech_refund
        assert manor.prestige == 0
        assert manor.prestige_silver_spent == 0
        assert PlayerTechnology.objects.get(manor=manor, tech_key="march_art").level == 0


@pytest.mark.django_db
def test_production_cancel_refunds_80_percent_and_preserves_binding(manor_factory):
    manor, _ = manor_factory(username="prod_cancel_80")
    manor.grain = 100
    manor.grain_capacity = 1000
    manor.silver = 100
    manor.silver_capacity = 1000
    manor.save(update_fields=["grain", "grain_capacity", "silver", "silver_capacity"])
    mat_tpl = ItemTemplate.objects.create(key="tong_cancel_80", name="铜锭", effect_type="resource")

    horse = HorseProduction.objects.create(
        manor=manor,
        horse_key="h",
        horse_name="马",
        grain_cost=103,
        base_duration=60,
        actual_duration=60,
        complete_at=timezone.now() + timedelta(minutes=5),
    )
    stable_service.cancel_horse_production(manor, horse.pk)
    manor.refresh_from_db()
    assert manor.grain == 182  # 100 + (103*8//10 = 82)

    livestock = LivestockProduction.objects.create(
        manor=manor,
        livestock_key="ji",
        livestock_name="鸡",
        grain_cost=55,
        base_duration=60,
        actual_duration=60,
        complete_at=timezone.now() + timedelta(minutes=5),
    )
    ranch_service.cancel_livestock_production(manor, livestock.pk)
    manor.refresh_from_db()
    assert manor.grain == 226  # 182 + 44

    smelt = SmeltingProduction.objects.create(
        manor=manor,
        metal_key="xi",
        metal_name="锡",
        cost_type=mat_tpl.key,
        cost_amount=19,
        output_is_bound=True,
        base_duration=60,
        actual_duration=60,
        complete_at=timezone.now() + timedelta(minutes=5),
    )
    smithy_service.cancel_smelting_production(manor, smelt.pk)
    inv = InventoryItem.objects.get(manor=manor, template=mat_tpl)
    assert inv.quantity == 15
    assert inv.bound_quantity == 15  # 保留绑定属性，防止洗绑

    equip = EquipmentProduction.objects.create(
        manor=manor,
        equipment_key="eq",
        equipment_name="甲",
        material_costs={mat_tpl.key: 11},
        output_is_bound=False,
        output_bound_quantity=1,
        base_duration=60,
        actual_duration=60,
        complete_at=timezone.now() + timedelta(minutes=5),
    )
    forge_service.cancel_equipment_forging(manor, equip.pk)
    inv.refresh_from_db()
    assert inv.quantity == 23  # 15 + (11*8//10 = 8)
    assert inv.bound_quantity == 23


@pytest.mark.django_db
def test_market_silver_overflow_and_returning_troop_overflow_send_alert_mails(
    manor_factory, django_capture_on_commit_callbacks
):
    seller, seller_user = manor_factory(username="ov_seller")
    buyer, buyer_user = manor_factory(username="ov_buyer")
    old_joined = timezone.now() - timedelta(days=30)
    seller_user.date_joined = old_joined
    buyer_user.date_joined = old_joined
    seller_user.save(update_fields=["date_joined"])
    buyer_user.save(update_fields=["date_joined"])

    seller.prestige = 5000
    seller.silver_capacity = 10_000
    seller.silver = 9_500
    seller.save(update_fields=["prestige", "silver_capacity", "silver"])

    buyer.prestige = 5000
    buyer.silver_capacity = 100_000
    buyer.silver = 50_000
    buyer.save(update_fields=["prestige", "silver_capacity", "silver"])

    item_tpl = ItemTemplate.objects.create(
        key="ov_item", name="溢出测试物", effect_type="tool", price=1000, tradeable=True
    )
    listing = MarketListing.objects.create(
        seller=seller,
        item_template=item_tpl,
        quantity=1,
        unit_price=10_000,
        total_price=10_000,
        duration=7200,
        listing_fee=5000,
        expires_at=timezone.now() + timedelta(hours=2),
        status=MarketListing.Status.ACTIVE,
    )

    tx = purchase_listing(buyer, listing.pk)
    seller.refresh_from_db()
    assert seller.silver == 10_000
    assert tx.seller_received == 500  # 税后 9000，仅入账 500，丢弃 8500
    alert = Message.objects.get(manor=seller, title="【银库已满】交易收入溢出提示")
    assert "8,500" in alert.body

    # 护院返程爆仓：维持丢弃并发送系统邮件提醒具体兵种与数量
    low_tpl, _ = TroopTemplate.objects.get_or_create(
        key="ov_low_troop", defaults={"name": "溢出测试民兵", "priority": 1}
    )
    PlayerTroop.objects.create(manor=seller, troop_template=low_tpl, count=troop_bank.MANOR_TROOP_CAPACITY)
    TroopBankStorage.objects.create(manor=seller, troop_template=low_tpl, count=troop_bank.TROOP_BANK_CAPACITY)

    from django.db import transaction

    with django_capture_on_commit_callbacks(execute=True):
        with transaction.atomic():
            locked_seller = Manor.objects.select_for_update().get(pk=seller.pk)
            res = troop_bank.return_troops_to_manor_or_bank_locked(
                locked_seller,
                {low_tpl.key: 7},
                add_to_manor=lambda *_args: None,
            )

    assert res["discarded"] == {low_tpl.key: 7}
    troop_alert = Message.objects.get(manor=seller, title="【护院超额】返程护院未能安置通知")
    assert "溢出测试民兵" in troop_alert.body
    assert "7" in troop_alert.body
