"""P0-2 踢馆反互刷声望/回收/奇遇及反小号门客过户专项回归测试。"""

from __future__ import annotations

import random
from datetime import timedelta
from types import SimpleNamespace

import pytest
from django.utils import timezone

from battle.models import BattleReport
from gameplay.constants import PVPConstants
from gameplay.models import JailPrisoner, Manor, RaidRun
from gameplay.services.raid.combat import battle as combat_battle
from gameplay.services.raid.combat.anti_farm import evaluate_raid_anti_farm_policy
from gameplay.services.raid.combat.capture import _resolve_raid_capture_outcomes
from gameplay.services.raid.combat.loot_protection import RepeatLootPolicy
from guests.models import Guest, GuestRarity, GuestStatus, GuestTemplate
from guilds.models import Guild, GuildMember, GuildMembershipHistory
from tests.raid_combat_battle.support import build_attacker_defender, build_run, stub_process_raid_battle_happy_path

pytestmark = pytest.mark.django_db


def _create_settled_raid(attacker, defender, *, created_at):
    report = BattleReport.objects.create(
        manor=attacker,
        opponent_name=defender.display_name,
        winner="attacker",
        battle_type="raid",
        starts_at=created_at,
        completed_at=created_at,
    )
    BattleReport.objects.filter(pk=report.pk).update(created_at=created_at)
    return RaidRun.objects.create(
        attacker=attacker,
        defender=defender,
        status=RaidRun.Status.COMPLETED,
        battle_report=report,
        battle_at=created_at,
        return_at=created_at,
        completed_at=created_at,
    )


def _create_guest_template(key: str) -> GuestTemplate:
    template, _ = GuestTemplate.objects.get_or_create(
        key=key,
        defaults={
            "name": f"测试门客-{key}",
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
    return template


def test_human_raid_grants_winner_prestige_without_deducting_loser_prestige(django_user_model):
    attacker, defender = build_attacker_defender(
        django_user_model,
        attacker_username="raid_af_no_loss_att",
        defender_username="raid_af_no_loss_def",
    )
    # 守方仅有建筑/科技声望（PVP 声望为 0），真人踢馆依然允许胜方加声望且不扣败方声望
    attacker.prestige = 500
    attacker.prestige_silver_spent = 500_000
    attacker.save(update_fields=["prestige", "prestige_silver_spent"])
    defender.prestige = 1000
    defender.prestige_silver_spent = 1_000_000
    defender.save(update_fields=["prestige", "prestige_silver_spent"])

    policy = evaluate_raid_anti_farm_policy(
        attacker,
        defender,
        is_attacker_victory=True,
        repeat_policy=RepeatLootPolicy(mode="normal"),
    )
    assert policy.is_human_pair is True
    assert policy.allow_winner_prestige_gain is True
    assert policy.prestige_block_reason == ""

    dummy_run = SimpleNamespace(
        attacker=attacker,
        defender=defender,
        attacker_id=attacker.pk,
        defender_id=defender.pk,
    )
    combat_battle._apply_prestige_changes(
        dummy_run,
        True,
        allow_winner_gain=policy.allow_winner_prestige_gain,
    )
    attacker.refresh_from_db()
    defender.refresh_from_db()
    assert attacker.prestige == 500 + PVPConstants.RAID_ATTACKER_WIN_PRESTIGE
    assert defender.prestige == 1000
    assert dummy_run.attacker_prestige_change == PVPConstants.RAID_ATTACKER_WIN_PRESTIGE
    assert dummy_run.defender_prestige_change == 0

    # 进攻失败时防守方加声望，进攻方不扣声望
    combat_battle._apply_prestige_changes(dummy_run, False, allow_winner_gain=True)
    attacker.refresh_from_db()
    defender.refresh_from_db()
    assert attacker.prestige == 500 + PVPConstants.RAID_ATTACKER_WIN_PRESTIGE
    assert defender.prestige == 1000 + PVPConstants.RAID_DEFENDER_WIN_PRESTIGE
    assert dummy_run.attacker_prestige_change == 0
    assert dummy_run.defender_prestige_change == PVPConstants.RAID_DEFENDER_WIN_PRESTIGE


def test_human_raid_pair_daily_limit_blocks_prestige_salvage_story_and_capture(django_user_model, monkeypatch):
    attacker, defender = build_attacker_defender(
        django_user_model,
        attacker_username="raid_af_pair_att",
        defender_username="raid_af_pair_def",
    )
    attacker.prestige = 500
    attacker.prestige_silver_spent = 0
    attacker.save(update_fields=["prestige", "prestige_silver_spent"])
    defender.prestige = 800
    defender.prestige_silver_spent = 0
    defender.save(update_fields=["prestige", "prestige_silver_spent"])

    now = timezone.now()
    # 24 小时内双向各打 1 场，合计达到上限 2 场
    _create_settled_raid(attacker, defender, created_at=now - timedelta(hours=3))
    _create_settled_raid(defender, attacker, created_at=now - timedelta(hours=1))

    policy = evaluate_raid_anti_farm_policy(
        attacker,
        defender,
        is_attacker_victory=True,
        repeat_policy=RepeatLootPolicy(mode="normal"),
        now=now,
    )
    assert policy.recent_pair_battle_count_24h == PVPConstants.RAID_PAIR_DAILY_REWARD_LIMIT
    assert policy.pair_daily_limit_reached is True
    assert policy.allow_winner_prestige_gain is False
    assert policy.allow_salvage_reward is False
    assert policy.allow_story_progress is False
    assert policy.allow_new_guest_capture is False
    assert policy.allow_third_party_capture is False

    # 全流程调用 process_raid_battle，确认跳过回收、七夕奇遇与声望增减，并写入审计元数据
    report = BattleReport.objects.create(
        manor=attacker,
        opponent_name=defender.display_name,
        winner="attacker",
        battle_type="raid",
        rounds=[{"round": 1}],
        starts_at=now,
        completed_at=now,
    )
    run = build_run(run_id=999001, attacker=attacker, defender=defender)
    run.battle_rewards = {}
    stub_process_raid_battle_happy_path(monkeypatch, run, attacker, defender, report)

    calls = {"prestige": [], "salvage": 0, "capture": [], "qixi": 0}
    monkeypatch.setattr(
        combat_battle,
        "_apply_prestige_changes",
        lambda *_a, **kw: calls["prestige"].append(kw),
    )
    monkeypatch.setattr(
        combat_battle,
        "_apply_salvage_reward",
        lambda *_a, **_kw: calls.__setitem__("salvage", calls["salvage"] + 1),
    )
    monkeypatch.setattr(
        combat_battle,
        "_apply_capture_reward",
        lambda *_a, **kw: calls["capture"].append(kw),
    )
    monkeypatch.setattr(
        "gameplay.services.qixi_magpie.record_qixi_magpie_progress_from_report",
        lambda *_a, **_kw: calls.__setitem__("qixi", calls["qixi"] + 1),
    )
    monkeypatch.setattr(combat_battle, "_send_raid_battle_messages", lambda *_a, **_kw: None)
    monkeypatch.setattr(combat_battle, "_dispatch_complete_raid_task", lambda *_a, **_kw: None)

    combat_battle.process_raid_battle(run, now=now)

    assert calls["salvage"] == 0
    assert calls["qixi"] == 0
    assert calls["prestige"] == [{"allow_winner_gain": False}]
    assert calls["capture"] == [{"allow_new_guest_capture": False, "allow_third_party_capture": False}]
    assert run.battle_rewards["anti_farm"]["prestige_block_reason"] == "pair_daily_limit"


def test_human_raid_repeat_loot_protection_blocks_prestige_salvage_and_story(django_user_model):
    attacker, defender = build_attacker_defender(
        django_user_model,
        attacker_username="raid_af_repeat_att",
        defender_username="raid_af_repeat_def",
    )
    defender.prestige = 1000
    defender.prestige_silver_spent = 0
    defender.save(update_fields=["prestige", "prestige_silver_spent"])

    policy = evaluate_raid_anti_farm_policy(
        attacker,
        defender,
        is_attacker_victory=True,
        repeat_policy=RepeatLootPolicy(mode="cooldown"),
    )
    assert policy.repeat_loot_blocked is True
    assert policy.allow_winner_prestige_gain is False
    assert policy.allow_salvage_reward is False
    assert policy.allow_story_progress is False
    assert policy.prestige_block_reason == "repeat_loot_cooldown"


def test_capture_anti_transfer_blocks_same_origin_and_recent_shared_guild_but_keeps_rescue(
    django_user_model, monkeypatch
):
    main_manor, alt_manor = build_attacker_defender(
        django_user_model,
        attacker_username="raid_af_cap_main",
        defender_username="raid_af_cap_alt",
    )
    monkeypatch.setattr(Manor, "jail_capacity", property(lambda _self: 5))

    now = timezone.now()
    tpl_a = _create_guest_template("raid_af_cap_guest_a")
    tpl_b = _create_guest_template("raid_af_cap_guest_b")

    # 1) 同原主 30 天内已俘虏过 1 次 -> 小号反向自杀撞大号（攻败）也禁止再次俘虏
    past_prisoner = JailPrisoner.objects.create(
        captor=main_manor,
        original_manor=alt_manor,
        guest_template=tpl_a,
        original_level=20,
        captured_loyalty=50,
        loyalty=50,
        status=JailPrisoner.Status.RELEASED,
    )
    JailPrisoner.objects.filter(pk=past_prisoner.pk).update(captured_at=now - timedelta(days=5))
    suicide_policy = evaluate_raid_anti_farm_policy(
        alt_manor,
        main_manor,
        is_attacker_victory=False,
        repeat_policy=RepeatLootPolicy(mode="normal"),
        now=now,
    )
    assert suicide_policy.allow_new_guest_capture is False
    assert suicide_policy.capture_block_reason == "same_origin_cooldown"

    # 实际执行攻败俘虏判定，验证 allow_new_guest_capture=False 对攻败同样生效
    alt_guest = Guest.objects.create(
        manor=alt_manor,
        template=tpl_b,
        status=GuestStatus.DEPLOYED,
        level=20,
        force=120,
        intellect=100,
        defense_stat=110,
        agility=90,
        current_hp=1800,
    )
    suicide_run = RaidRun.objects.create(
        attacker=alt_manor,
        defender=main_manor,
        status=RaidRun.Status.RETURNING,
        battle_at=now,
        return_at=now,
    )
    suicide_run.guests.add(alt_guest)
    suicide_report = SimpleNamespace(winner="defender")
    outcomes_blocked = _resolve_raid_capture_outcomes(
        suicide_run,
        suicide_report,
        is_attacker_victory=False,
        rng=random.Random(1),
        allow_new_guest_capture=False,
    )
    assert outcomes_blocked == {}
    assert not JailPrisoner.objects.filter(captor=main_manor, status=JailPrisoner.Status.HELD).exists()

    # 2) 当前同帮与 7 天前同帮（即便小号跳槽到第二个帮会）均阻断新增俘虏与第三方夺俘
    JailPrisoner.objects.all().delete()
    guild_1 = Guild.objects.create(name="过户检测一帮", founder=main_manor.user, is_active=True)
    guild_2 = Guild.objects.create(name="过户检测二帮", founder=alt_manor.user, is_active=True)
    GuildMember.objects.create(guild=guild_1, user=main_manor.user, position="leader", is_active=True)
    GuildMembershipHistory.objects.create(
        user=main_manor.user,
        guild=guild_1,
        joined_at=now - timedelta(days=20),
        left_at=None,
    )
    # 小号 3 天前离开一帮并跳槽到二帮
    GuildMember.objects.create(guild=guild_2, user=alt_manor.user, position="leader", is_active=True)
    GuildMembershipHistory.objects.create(
        user=alt_manor.user,
        guild=guild_1,
        joined_at=now - timedelta(days=10),
        left_at=now - timedelta(days=3),
        leave_reason="left",
    )
    GuildMembershipHistory.objects.create(
        user=alt_manor.user,
        guild=guild_2,
        joined_at=now - timedelta(days=2),
        left_at=None,
    )

    guild_policy = evaluate_raid_anti_farm_policy(
        alt_manor,
        main_manor,
        is_attacker_victory=False,
        repeat_policy=RepeatLootPolicy(mode="normal"),
        now=now,
    )
    assert guild_policy.allow_new_guest_capture is False
    assert guild_policy.allow_third_party_capture is False
    assert guild_policy.capture_block_reason == "shared_guild_cooldown"

    # 3) 即使 allow_new_guest_capture=False，进攻获胜仍可 100% 解救自家被俘门客
    held_own = JailPrisoner.objects.create(
        captor=alt_manor,
        original_manor=main_manor,
        guest_template=tpl_a,
        original_level=25,
        captured_loyalty=60,
        loyalty=60,
        status=JailPrisoner.Status.HELD,
        guest_snapshot={"level": 25, "force": 120, "intellect": 100, "defense_stat": 110, "agility": 90},
    )
    JailPrisoner.objects.filter(pk=held_own.pk).update(captured_at=now - timedelta(hours=2))
    rescue_run = RaidRun.objects.create(
        attacker=main_manor,
        defender=alt_manor,
        status=RaidRun.Status.RETURNING,
        battle_at=now,
        return_at=now,
    )
    rescue_outcomes = _resolve_raid_capture_outcomes(
        rescue_run,
        SimpleNamespace(winner="attacker"),
        is_attacker_victory=True,
        rng=random.Random(1),
        allow_new_guest_capture=False,
        allow_third_party_capture=False,
    )
    assert "rescue" in rescue_outcomes
    assert rescue_outcomes["rescue"]["source"] == "rescue_own"
    assert "capture" not in rescue_outcomes
    assert "third_party_capture" not in rescue_outcomes


def test_bot_raids_exempt_from_human_anti_farm_rules(django_user_model, monkeypatch):
    attacker, bot_defender = build_attacker_defender(
        django_user_model,
        attacker_username="raid_af_bot_human",
        defender_username="raid_af_bot_npc",
    )
    now = timezone.now()
    for hour in range(1, 5):
        _create_settled_raid(attacker, bot_defender, created_at=now - timedelta(hours=hour))

    monkeypatch.setattr(
        "gameplay.services.raid.combat.anti_farm.is_bot_manor_id",
        lambda manor_id: manor_id == bot_defender.pk,
    )

    policy = evaluate_raid_anti_farm_policy(
        attacker,
        bot_defender,
        is_attacker_victory=True,
        repeat_policy=RepeatLootPolicy(mode="cooldown"),
        now=now,
    )
    assert policy.is_human_pair is False
    assert policy.allow_winner_prestige_gain is True
    assert policy.allow_salvage_reward is True
    assert policy.allow_story_progress is True
    assert policy.allow_new_guest_capture is True
    assert policy.allow_third_party_capture is True


def test_third_party_steal_blocks_guild_and_origin_laundering_and_preserves_middleman_cooldown(
    django_user_model, monkeypatch
):
    from gameplay.services.raid.combat.capture import _try_steal_third_party_prisoner

    main_manor, alt_manor = build_attacker_defender(
        django_user_model,
        attacker_username="launder_main",
        defender_username="launder_alt",
    )
    middleman_manor, bystander_manor = build_attacker_defender(
        django_user_model,
        attacker_username="launder_middleman",
        defender_username="launder_bystander",
    )
    monkeypatch.setattr(Manor, "jail_capacity", property(lambda _self: 5))
    monkeypatch.setattr("gameplay.services.raid.combat.capture.get_raid_third_party_steal_rate", lambda: 1.0)

    now = timezone.now()
    tpl = _create_guest_template("launder_test_tpl")

    # 1) 大号与小号在 7 天内同帮：即使门客关在第三方（甚至 Bot）监牢里，大号也禁止夺取小号门客
    shared_guild = Guild.objects.create(name="洗白阻断帮", founder=main_manor.user, is_active=True)
    GuildMembershipHistory.objects.create(
        user=main_manor.user, guild=shared_guild, joined_at=now - timedelta(days=10), left_at=None
    )
    GuildMembershipHistory.objects.create(
        user=alt_manor.user,
        guild=shared_guild,
        joined_at=now - timedelta(days=10),
        left_at=now - timedelta(days=2),
        leave_reason="left",
    )
    alt_in_middleman_jail = JailPrisoner.objects.create(
        captor=middleman_manor,
        original_manor=alt_manor,
        guest_template=tpl,
        original_level=30,
        captured_loyalty=50,
        loyalty=50,
        status=JailPrisoner.Status.HELD,
    )
    stolen_blocked = _try_steal_third_party_prisoner(
        main_manor,
        middleman_manor,
        rng=random.Random(1),
        locked_manors={main_manor.pk: main_manor, middleman_manor.pk: middleman_manor},
    )
    assert stolen_blocked is None
    alt_in_middleman_jail.refresh_from_db()
    assert alt_in_middleman_jail.captor_id == middleman_manor.pk

    # 2) 无同帮关系的正常第三方夺俘：大号从中间人夺走路人门客后，中间人对路人的 30 天冷却仍保留（防 A->B->C 无限过户）
    bystander_prisoner = JailPrisoner.objects.create(
        captor=middleman_manor,
        original_manor=bystander_manor,
        guest_template=tpl,
        original_level=30,
        captured_loyalty=50,
        loyalty=50,
        status=JailPrisoner.Status.HELD,
    )
    stolen_ok = _try_steal_third_party_prisoner(
        main_manor,
        middleman_manor,
        rng=random.Random(1),
        locked_manors={main_manor.pk: main_manor, middleman_manor.pk: middleman_manor},
    )
    assert stolen_ok is not None
    bystander_prisoner.refresh_from_db()
    assert bystander_prisoner.captor_id == main_manor.pk
    assert any(
        entry.get("captor_id") == middleman_manor.pk
        for entry in (bystander_prisoner.guest_snapshot or {}).get("prior_captors", [])
    )

    # 中间人 30 天内再次攻打路人仍被同原主冷却拦截
    middleman_policy = evaluate_raid_anti_farm_policy(
        middleman_manor,
        bystander_manor,
        is_attacker_victory=True,
        repeat_policy=RepeatLootPolicy(mode="normal"),
        now=timezone.now(),
    )
    assert middleman_policy.allow_new_guest_capture is False
    assert middleman_policy.capture_block_reason == "same_origin_cooldown"

    # 大号在 30 天内也不能再次从任何第三者监牢夺取同一路人的第 2 名门客
    JailPrisoner.objects.create(
        captor=middleman_manor,
        original_manor=bystander_manor,
        guest_template=tpl,
        original_level=25,
        captured_loyalty=50,
        loyalty=50,
        status=JailPrisoner.Status.HELD,
    )
    second_steal = _try_steal_third_party_prisoner(
        main_manor,
        middleman_manor,
        rng=random.Random(1),
        locked_manors={main_manor.pk: main_manor, middleman_manor.pk: middleman_manor},
    )
    assert second_steal is None

    # 3) 监牢邮件归还（PENDING_RETURN）将 captor 覆写为原主时，也必须保留原俘获方的 30 天同原主冷却
    from gameplay.services.jail_return import deliver_prisoner_back_to_original_manor_locked

    full_captor, full_origin = build_attacker_defender(
        django_user_model,
        attacker_username="pending_ret_captor",
        defender_username="pending_ret_origin",
    )
    for idx in range(full_origin.guest_capacity):
        Guest.objects.create(
            manor=full_origin,
            template=_create_guest_template(f"pending_fill_{idx}"),
            status=GuestStatus.IDLE,
            level=1,
            force=10,
            intellect=10,
            defense_stat=10,
            agility=10,
            current_hp=100,
        )
    pending_prisoner = JailPrisoner.objects.create(
        captor=full_captor,
        original_manor=full_origin,
        guest_template=tpl,
        original_level=20,
        captured_loyalty=50,
        loyalty=50,
        status=JailPrisoner.Status.HELD,
    )
    ret_result = deliver_prisoner_back_to_original_manor_locked(
        pending_prisoner,
        reason="release",
        locked_original_manor=full_origin,
        send_direct_notice=False,
    )
    assert ret_result.destination == "mail"
    pending_prisoner.refresh_from_db()
    assert pending_prisoner.captor_id == full_origin.pk
    after_mail_return_policy = evaluate_raid_anti_farm_policy(
        full_captor,
        full_origin,
        is_attacker_victory=True,
        repeat_policy=RepeatLootPolicy(mode="normal"),
        now=timezone.now(),
    )
    assert after_mail_return_policy.allow_new_guest_capture is False
    assert after_mail_return_policy.capture_block_reason == "same_origin_cooldown"


def test_pair_daily_limit_blocks_loot_and_defender_suicide_cannot_block_counter_capture(django_user_model):
    attacker, defender = build_attacker_defender(
        django_user_model,
        attacker_username="af_suicide_atk",
        defender_username="af_suicide_def",
    )
    now = timezone.now()

    # 1) 攻方先打满 2 场后，第 3 场连掠夺与胜利忠诚度一并阻断
    _create_settled_raid(attacker, defender, created_at=now - timedelta(hours=3))
    _create_settled_raid(attacker, defender, created_at=now - timedelta(hours=2))
    fwd_policy = evaluate_raid_anti_farm_policy(
        attacker,
        defender,
        is_attacker_victory=True,
        repeat_policy=RepeatLootPolicy(mode="normal"),
        now=now,
    )
    assert fwd_policy.pair_daily_limit_reached is True
    assert fwd_policy.allow_loot is False
    assert fwd_policy.allow_victory_loyalty is False
    assert fwd_policy.allow_new_guest_capture is False
    assert fwd_policy.allow_third_party_capture is False

    # 1b) 攻方主动送 2 场自杀局（attacker -> defender 战败）后，第 3 次进攻获胜的掠夺仍被封禁
    suicide_atk, suicide_def = build_attacker_defender(
        django_user_model,
        attacker_username="af_self_suicide_atk",
        defender_username="af_self_suicide_def",
    )
    for hours_ago in (3, 2):
        ts = now - timedelta(hours=hours_ago)
        rep = BattleReport.objects.create(
            manor=suicide_atk,
            opponent_name=suicide_def.display_name,
            winner="defender",
            battle_type="raid",
            starts_at=ts,
            completed_at=ts,
        )
        BattleReport.objects.filter(pk=rep.pk).update(created_at=ts)
        RaidRun.objects.create(
            attacker=suicide_atk,
            defender=suicide_def,
            status=RaidRun.Status.COMPLETED,
            is_attacker_victory=False,
            battle_report=rep,
            battle_at=ts,
            return_at=ts,
            completed_at=ts,
        )
    atk_suicide_third_policy = evaluate_raid_anti_farm_policy(
        suicide_atk,
        suicide_def,
        is_attacker_victory=True,
        repeat_policy=RepeatLootPolicy(mode="normal"),
        now=now,
    )
    assert atk_suicide_third_policy.pair_daily_limit_reached is True
    assert atk_suicide_third_policy.allow_loot is False
    assert atk_suicide_third_policy.allow_new_guest_capture is False
    assert atk_suicide_third_policy.allow_third_party_capture is False

    # 2) 若 2 场均为守方单向送死局（defender -> attacker 战败），受害者反击获胜仍可正常掠夺与抓将/夺俘
    victim, griefer = build_attacker_defender(
        django_user_model,
        attacker_username="af_victim",
        defender_username="af_griefer",
    )
    for hours_ago in (3, 2):
        ts = now - timedelta(hours=hours_ago)
        rep = BattleReport.objects.create(
            manor=griefer,
            opponent_name=victim.display_name,
            winner="defender",
            battle_type="raid",
            starts_at=ts,
            completed_at=ts,
        )
        BattleReport.objects.filter(pk=rep.pk).update(created_at=ts)
        RaidRun.objects.create(
            attacker=griefer,
            defender=victim,
            status=RaidRun.Status.COMPLETED,
            is_attacker_victory=False,
            battle_report=rep,
            battle_at=ts,
            return_at=ts,
            completed_at=ts,
        )
    counter_policy = evaluate_raid_anti_farm_policy(
        victim,
        griefer,
        is_attacker_victory=True,
        repeat_policy=RepeatLootPolicy(mode="normal"),
        now=now,
    )
    assert counter_policy.pair_daily_limit_reached is True
    assert counter_policy.allow_loot is True
    assert counter_policy.allow_new_guest_capture is True
    assert counter_policy.allow_third_party_capture is True


def test_alt_laundering_bot_origin_prisoner_blocked_by_captor_cooldown(django_user_model, monkeypatch):
    from gameplay.services.raid.combat.capture import _try_steal_third_party_prisoner

    main_manor, alt_manor = build_attacker_defender(
        django_user_model,
        attacker_username="bot_launder_main",
        defender_username="bot_launder_alt",
    )
    bot_origin, _unused = build_attacker_defender(
        django_user_model,
        attacker_username="bot_launder_origin",
        defender_username="bot_launder_unused",
    )
    monkeypatch.setattr(Manor, "jail_capacity", property(lambda _self: 5))
    monkeypatch.setattr("gameplay.services.raid.combat.capture.get_raid_third_party_steal_rate", lambda: 1.0)
    monkeypatch.setattr(
        "gameplay.services.raid.combat.anti_farm.is_bot_manor_id",
        lambda manor_id: manor_id == bot_origin.pk,
    )

    tpl = _create_guest_template("bot_launder_tpl")
    p1 = JailPrisoner.objects.create(
        captor=alt_manor,
        original_manor=bot_origin,
        guest_template=tpl,
        original_level=40,
        captured_loyalty=50,
        loyalty=50,
        status=JailPrisoner.Status.HELD,
    )
    first_steal = _try_steal_third_party_prisoner(
        main_manor,
        alt_manor,
        rng=random.Random(1),
        locked_manors={main_manor.pk: main_manor, alt_manor.pk: alt_manor},
    )
    assert first_steal is not None
    p1.refresh_from_db()
    assert p1.captor_id == main_manor.pk

    # 30 天内从同一真人小号监牢再洗第 2 个 Bot 出身俘虏必须被拦截
    JailPrisoner.objects.create(
        captor=alt_manor,
        original_manor=bot_origin,
        guest_template=tpl,
        original_level=40,
        captured_loyalty=50,
        loyalty=50,
        status=JailPrisoner.Status.HELD,
    )
    second_steal = _try_steal_third_party_prisoner(
        main_manor,
        alt_manor,
        rng=random.Random(1),
        locked_manors={main_manor.pk: main_manor, alt_manor.pk: alt_manor},
    )
    assert second_steal is None


def test_raid_prestige_never_deducts_loser_and_respects_allow_winner_gain(django_user_model):
    winner, loser = build_attacker_defender(
        django_user_model,
        attacker_username="no_loss_winner",
        defender_username="no_loss_loser",
    )
    winner.prestige = 500
    winner.prestige_silver_spent = 500 * 1000
    winner.save(update_fields=["prestige", "prestige_silver_spent"])

    # 败方即使有额外 PVP 声望，战败也不再扣除声望；胜方正常满额获得声望
    loser.prestige = 150
    loser.prestige_silver_spent = 100 * 1000
    loser.save(update_fields=["prestige", "prestige_silver_spent"])

    run = SimpleNamespace(attacker=winner, defender=loser, attacker_id=winner.pk, defender_id=loser.pk)
    combat_battle._apply_prestige_changes(
        run,
        is_attacker_victory=True,
        allow_winner_gain=True,
    )
    winner.refresh_from_db()
    loser.refresh_from_db()
    assert winner.prestige == 500 + PVPConstants.RAID_ATTACKER_WIN_PRESTIGE
    assert loser.prestige == 150
    assert run.attacker_prestige_change == PVPConstants.RAID_ATTACKER_WIN_PRESTIGE
    assert run.defender_prestige_change == 0

    # 被反互刷上限拦截时（allow_winner_gain=False），双方声望均无变化
    combat_battle._apply_prestige_changes(
        run,
        is_attacker_victory=True,
        allow_winner_gain=False,
    )
    winner.refresh_from_db()
    loser.refresh_from_db()
    assert winner.prestige == 500 + PVPConstants.RAID_ATTACKER_WIN_PRESTIGE
    assert loser.prestige == 150
    assert run.attacker_prestige_change == 0
    assert run.defender_prestige_change == 0


def test_refresh_raid_runs_preserves_custom_now_func(django_user_model):
    from gameplay.services.raid.combat.refresh import refresh_raid_runs
    from gameplay.services.raid.combat.refresh_flow import (
        collect_due_raid_run_ids,
        dispatch_async_raid_refresh,
        process_due_raid_run_ids,
    )

    attacker, defender = build_attacker_defender(
        django_user_model,
        attacker_username="rf_now_atk",
        defender_username="rf_now_def",
    )
    custom_now = timezone.now() + timedelta(minutes=10)
    run = RaidRun.objects.create(
        attacker=attacker,
        defender=defender,
        status=RaidRun.Status.MARCHING,
        battle_at=custom_now - timedelta(seconds=5),
        return_at=custom_now + timedelta(minutes=10),
    )
    observed_nows = []

    def _fake_process(raid_run, now=None):
        observed_nows.append((raid_run.pk, now))

    refresh_raid_runs(
        attacker,
        prefer_async=False,
        now_func=lambda: custom_now,
        raid_run_model=RaidRun,
        collect_due_raid_run_ids=collect_due_raid_run_ids,
        dispatch_async_raid_refresh=dispatch_async_raid_refresh,
        logger=SimpleNamespace(warning=lambda *_a, **_k: None),
        import_raid_refresh_tasks=lambda: (None, None),
        try_dispatch_raid_refresh_task=lambda *_a, **_k: False,
        process_due_raid_run_ids=process_due_raid_run_ids,
        process_raid_battle=_fake_process,
        finalize_raid=lambda *_a, **_k: None,
    )
    assert observed_nows == [(run.pk, custom_now)]


def test_anti_farm_blocked_loot_raid_does_not_count_toward_repeat_loot_shield(django_user_model):
    from gameplay.services.raid.combat.loot_protection import evaluate_defender_repeat_loot_policy

    attacker, defender = build_attacker_defender(
        django_user_model,
        attacker_username="af_repeat_shield_atk",
        defender_username="af_repeat_shield_def",
    )
    now = timezone.now()

    for minutes_ago in (15, 90):
        ts = now - timedelta(minutes=minutes_ago)
        run = _create_settled_raid(attacker, defender, created_at=ts)
        run.is_attacker_victory = True
        run.battle_rewards = {"anti_farm": {"allow_loot": False, "prestige_block_reason": "pair_daily_limit"}}
        run.save(update_fields=["is_attacker_victory", "battle_rewards"])

    policy = evaluate_defender_repeat_loot_policy(defender, now=now)
    assert policy.mode == ""
    assert policy.loot_multiplier == 1.0
    assert policy.allow_new_guest_capture is True
    assert policy.recent_looted_count_24h == 0

    # 正常未被反互刷免掠拦截的战败仍正常计入 60 分钟保护与 24 小时次数
    normal_run = _create_settled_raid(attacker, defender, created_at=now - timedelta(minutes=10))
    normal_run.is_attacker_victory = True
    normal_run.battle_rewards = {"anti_farm": {"allow_loot": True}}
    normal_run.save(update_fields=["is_attacker_victory", "battle_rewards"])

    policy_after = evaluate_defender_repeat_loot_policy(defender, now=now)
    assert policy_after.mode == "cooldown"
    assert policy_after.recent_looted_count_24h == 1


def test_prior_captor_transfer_tracking_blocks_day29_bot_laundering_and_avoids_false_positives(
    django_user_model, monkeypatch
):
    from gameplay.services.raid.combat.anti_farm import has_recent_transfer_from_captor
    from gameplay.services.raid.combat.capture import _try_steal_third_party_prisoner

    main_manor, alt_manor = build_attacker_defender(
        django_user_model,
        attacker_username="d29_main",
        defender_username="d29_alt",
    )
    bot_origin, _unused = build_attacker_defender(
        django_user_model,
        attacker_username="d29_bot_origin",
        defender_username="d29_unused",
    )
    monkeypatch.setattr(Manor, "jail_capacity", property(lambda _self: 10))
    monkeypatch.setattr("gameplay.services.raid.combat.capture.get_raid_third_party_steal_rate", lambda: 1.0)
    monkeypatch.setattr(
        "gameplay.services.raid.combat.anti_farm.is_bot_manor_id",
        lambda manor_id: manor_id == bot_origin.pk,
    )

    tpl = _create_guest_template("d29_transfer_tpl")
    day0 = timezone.now() - timedelta(days=30)
    day29_23h = day0 + timedelta(days=29, hours=23)
    day30_01h = day0 + timedelta(days=30, hours=1)

    # 1) Day-0 抓的 Bot 俘虏在 Day-29 23:00 被转手给 main；2 小时后（Day-30 01:00）再洗第 2 个 Bot 俘虏仍须被拦截
    p1 = JailPrisoner.objects.create(
        captor=alt_manor,
        original_manor=bot_origin,
        guest_template=tpl,
        original_level=40,
        captured_loyalty=50,
        loyalty=50,
        status=JailPrisoner.Status.HELD,
    )
    JailPrisoner.objects.filter(pk=p1.pk).update(captured_at=day0)
    p1.refresh_from_db()

    first_steal = _try_steal_third_party_prisoner(
        main_manor,
        alt_manor,
        rng=random.Random(1),
        locked_manors={main_manor.pk: main_manor, alt_manor.pk: alt_manor},
        now=day29_23h,
    )
    assert first_steal is not None
    p1.refresh_from_db()
    prior_entries = (p1.guest_snapshot or {}).get("prior_captors", [])
    assert any(
        entry.get("captor_id") == alt_manor.pk
        and entry.get("transferred_to_id") == main_manor.pk
        and entry.get("transferred_at") == day29_23h.isoformat()
        for entry in prior_entries
    )

    p2 = JailPrisoner.objects.create(
        captor=alt_manor,
        original_manor=bot_origin,
        guest_template=tpl,
        original_level=40,
        captured_loyalty=50,
        loyalty=50,
        status=JailPrisoner.Status.HELD,
    )
    JailPrisoner.objects.filter(pk=p2.pk).update(captured_at=day29_23h)
    assert has_recent_transfer_from_captor(main_manor.pk, alt_manor.pk, now=day30_01h) is True
    second_steal = _try_steal_third_party_prisoner(
        main_manor,
        alt_manor,
        rng=random.Random(1),
        locked_manors={main_manor.pk: main_manor, alt_manor.pk: alt_manor},
        now=day30_01h,
    )
    assert second_steal is None
    p2.refresh_from_db()
    assert p2.status == JailPrisoner.Status.HELD
    assert p2.captor_id == alt_manor.pk

    # 2) X -> Y -> Z 链式转手：Z 仍可从 X 夺俘（不误杀传递关系），但 Z 不可再次从 Y 夺俘
    manor_x, manor_y = build_attacker_defender(
        django_user_model,
        attacker_username="chain_x",
        defender_username="chain_y",
    )
    manor_z, _ = build_attacker_defender(
        django_user_model,
        attacker_username="chain_z",
        defender_username="chain_z_unused",
    )
    t0 = timezone.now() - timedelta(days=3)
    t1 = t0 + timedelta(hours=2)
    t2 = t0 + timedelta(hours=4)
    t3 = t0 + timedelta(hours=6)

    p_xyz = JailPrisoner.objects.create(
        captor=manor_x,
        original_manor=bot_origin,
        guest_template=tpl,
        original_level=30,
        captured_loyalty=50,
        loyalty=50,
        status=JailPrisoner.Status.HELD,
    )
    JailPrisoner.objects.filter(pk=p_xyz.pk).update(captured_at=t0)
    assert (
        _try_steal_third_party_prisoner(
            manor_y,
            manor_x,
            rng=random.Random(1),
            locked_manors={manor_y.pk: manor_y, manor_x.pk: manor_x},
            now=t1,
        )
        is not None
    )
    assert (
        _try_steal_third_party_prisoner(
            manor_z,
            manor_y,
            rng=random.Random(1),
            locked_manors={manor_z.pk: manor_z, manor_y.pk: manor_y},
            now=t2,
        )
        is not None
    )

    assert has_recent_transfer_from_captor(manor_z.pk, manor_x.pk, now=t3) is False
    assert has_recent_transfer_from_captor(manor_z.pk, manor_y.pk, now=t3) is True

    # 实际夺俘验证：Z 从 X 夺取另一名 Bot 俘虏成功
    p_x_other = JailPrisoner.objects.create(
        captor=manor_x,
        original_manor=bot_origin,
        guest_template=tpl,
        original_level=30,
        captured_loyalty=50,
        loyalty=50,
        status=JailPrisoner.Status.HELD,
    )
    JailPrisoner.objects.filter(pk=p_x_other.pk).update(captured_at=t1)
    assert (
        _try_steal_third_party_prisoner(
            manor_z,
            manor_x,
            rng=random.Random(1),
            locked_manors={manor_z.pk: manor_z, manor_x.pk: manor_x},
            now=t3,
        )
        is not None
    )

    # 3) A -> B -> C 转手：A 仍可从 B 夺俘（不反向误杀），而 B 仍不可再次从 A 夺俘
    manor_a, manor_b = build_attacker_defender(
        django_user_model,
        attacker_username="rev_a",
        defender_username="rev_b",
    )
    manor_c, _ = build_attacker_defender(
        django_user_model,
        attacker_username="rev_c",
        defender_username="rev_c_unused",
    )
    p_abc = JailPrisoner.objects.create(
        captor=manor_a,
        original_manor=bot_origin,
        guest_template=tpl,
        original_level=30,
        captured_loyalty=50,
        loyalty=50,
        status=JailPrisoner.Status.HELD,
    )
    JailPrisoner.objects.filter(pk=p_abc.pk).update(captured_at=t0)
    assert (
        _try_steal_third_party_prisoner(
            manor_b,
            manor_a,
            rng=random.Random(1),
            locked_manors={manor_b.pk: manor_b, manor_a.pk: manor_a},
            now=t1,
        )
        is not None
    )
    assert (
        _try_steal_third_party_prisoner(
            manor_c,
            manor_b,
            rng=random.Random(1),
            locked_manors={manor_c.pk: manor_c, manor_b.pk: manor_b},
            now=t2,
        )
        is not None
    )

    assert has_recent_transfer_from_captor(manor_a.pk, manor_b.pk, now=t3) is False
    assert has_recent_transfer_from_captor(manor_b.pk, manor_a.pk, now=t3) is True

    p_b_other = JailPrisoner.objects.create(
        captor=manor_b,
        original_manor=bot_origin,
        guest_template=tpl,
        original_level=30,
        captured_loyalty=50,
        loyalty=50,
        status=JailPrisoner.Status.HELD,
    )
    JailPrisoner.objects.filter(pk=p_b_other.pk).update(captured_at=t1)
    assert (
        _try_steal_third_party_prisoner(
            manor_a,
            manor_b,
            rng=random.Random(1),
            locked_manors={manor_a.pk: manor_a, manor_b.pk: manor_b},
            now=t3,
        )
        is not None
    )

    # 4) 兼容不含 transferred_to_id 的旧快照：A -> B -> C 不反向误杀 A 对 B，但仍拦截 B 对 A
    leg_a, leg_b = build_attacker_defender(
        django_user_model,
        attacker_username="leg_a",
        defender_username="leg_b",
    )
    leg_c, _ = build_attacker_defender(
        django_user_model,
        attacker_username="leg_c",
        defender_username="leg_c_unused",
    )
    p_leg = JailPrisoner.objects.create(
        captor=leg_c,
        original_manor=bot_origin,
        guest_template=tpl,
        original_level=30,
        captured_loyalty=50,
        loyalty=50,
        status=JailPrisoner.Status.HELD,
        guest_snapshot={
            "prior_captors": [
                {"captor_id": leg_a.pk, "captured_at": t0.isoformat()},
                {"captor_id": leg_b.pk, "captured_at": t1.isoformat()},
            ]
        },
    )
    JailPrisoner.objects.filter(pk=p_leg.pk).update(captured_at=t2)
    assert has_recent_transfer_from_captor(leg_a.pk, leg_b.pk, now=t3) is False
    assert has_recent_transfer_from_captor(leg_b.pk, leg_a.pk, now=t3) is True


@pytest.mark.django_db
def test_same_run_capture_does_not_block_third_party_steal_and_hoists_captor_check(
    django_user_model, settings, monkeypatch
):
    from unittest.mock import patch

    from gameplay.services.raid.combat import anti_farm as anti_farm_module
    from gameplay.services.raid.combat.capture import _try_steal_third_party_prisoner
    from gameplay.services.raid.combat.messaging import _send_raid_battle_messages

    settings.RAID_DEFENDER_DEFEAT_CAPTURE_RATE = 1.0
    settings.RAID_THIRD_PARTY_PRISONER_STEAL_RATE = 1.0
    monkeypatch.setattr(Manor, "jail_capacity", property(lambda _self: 5))

    attacker, defender = build_attacker_defender(
        django_user_model,
        attacker_username="same_run_att",
        defender_username="same_run_def",
    )
    third_origin, _ = build_attacker_defender(
        django_user_model,
        attacker_username="same_run_third",
        defender_username="same_run_unused",
    )

    tpl_active, _ = GuestTemplate.objects.get_or_create(
        key="same_run_active_tpl",
        defaults={"name": "出战守将", "rarity": GuestRarity.PURPLE, "archetype": "military"},
    )
    tpl_prisoner, _ = GuestTemplate.objects.get_or_create(
        key="same_run_third_tpl",
        defaults={"name": "敌牢三方将", "rarity": GuestRarity.BLUE, "archetype": "military"},
    )
    def_guest = Guest.objects.create(manor=defender, template=tpl_active, level=30, current_hp=100)
    third_prisoner = JailPrisoner.objects.create(
        captor=defender,
        original_manor=third_origin,
        guest_template=tpl_prisoner,
        original_level=25,
        captured_loyalty=60,
        loyalty=60,
        status=JailPrisoner.Status.HELD,
    )

    now = timezone.now()
    report = BattleReport.objects.create(
        manor=attacker,
        opponent_name=defender.display_name,
        battle_type="raid",
        winner="attacker",
        starts_at=now,
        completed_at=now,
        attacker_team=[],
        defender_team=[{"guest_id": def_guest.pk}],
    )
    run = RaidRun.objects.create(
        attacker=attacker,
        defender=defender,
        status=RaidRun.Status.RETURNING,
        travel_time=60,
        battle_report=report,
        is_attacker_victory=True,
    )

    outcomes = _resolve_raid_capture_outcomes(run, report, True, rng=random.Random(1), now=now)
    assert "capture" in outcomes
    assert "third_party_capture" in outcomes
    third_prisoner.refresh_from_db()
    assert third_prisoner.captor_id == attacker.pk

    # 次场（不同 raid_run）仍受与 defender 之间的 30 天反过户冷却拦截，且面对多囚徒仅评估一次关押方校验。
    for _ in range(3):
        JailPrisoner.objects.create(
            captor=defender,
            original_manor=third_origin,
            guest_template=tpl_prisoner,
            original_level=25,
            captured_loyalty=60,
            loyalty=60,
            status=JailPrisoner.Status.HELD,
        )
    with patch(
        "gameplay.services.raid.combat.anti_farm.can_steal_prisoner_from_captor",
        wraps=anti_farm_module.can_steal_prisoner_from_captor,
    ) as spy_captor_check:
        blocked = _try_steal_third_party_prisoner(
            attacker,
            defender,
            rng=random.Random(1),
            locked_manors={attacker.pk: attacker, defender.pk: defender},
            now=now + timedelta(minutes=5),
            exclude_raid_run_id=run.pk + 999,
        )
    assert blocked is None
    assert spy_captor_check.call_count == 1

    # 守方送自杀局触发反击获胜（allow_loot=True 且 prestige_block_reason=pair_daily_limit）战报不得误报“不计掠夺”。
    run.battle_rewards = {
        "anti_farm": {
            "prestige_block_reason": "pair_daily_limit",
            "allow_loot": True,
        }
    }
    run.loot_resources = {"silver": 1200}
    run.loot_items = {}
    run.attacker_prestige_change = 0
    run.defender_prestige_change = 0
    _send_raid_battle_messages(run)
    attacker_mail = attacker.messages.order_by("-id").first()
    assert attacker_mail is not None
    assert "本场不计声望、战斗回收、剧情进度与胜利忠诚度（掠夺与俘虏不受影响）" in attacker_mail.body
    assert "不计声望、掠夺与战斗回收" not in attacker_mail.body


def test_single_defender_suicide_cannot_unlock_second_attacker_loot_and_capture(django_user_model):
    """堵死「小号先自杀 1 局→大号连踢 2 局（第 3 局仍拿掠夺与抓将/夺俘）」漏洞，同时保留正常 2 局互踢与单次反击。"""
    main_manor, alt_manor = build_attacker_defender(
        django_user_model,
        attacker_username="af_one_sui_main",
        defender_username="af_one_sui_alt",
    )
    now = timezone.now()

    # 1) 小号先主动自杀撞大号 1 次（总场次 1）
    t1 = now - timedelta(hours=3)
    rep1 = BattleReport.objects.create(
        manor=alt_manor,
        opponent_name=main_manor.display_name,
        winner="defender",
        battle_type="raid",
        starts_at=t1,
        completed_at=t1,
    )
    BattleReport.objects.filter(pk=rep1.pk).update(created_at=t1)
    RaidRun.objects.create(
        attacker=alt_manor,
        defender=main_manor,
        status=RaidRun.Status.COMPLETED,
        is_attacker_victory=False,
        battle_report=rep1,
        battle_at=t1,
        return_at=t1,
        completed_at=t1,
    )
    # 大号第 1 次正向踢小号（总场次=1 < 2）-> 正常放行
    second_policy = evaluate_raid_anti_farm_policy(
        main_manor,
        alt_manor,
        is_attacker_victory=True,
        repeat_policy=RepeatLootPolicy(mode="normal"),
        now=now - timedelta(hours=2),
    )
    assert second_policy.pair_daily_limit_reached is False
    assert second_policy.allow_loot is True
    assert second_policy.allow_new_guest_capture is True

    # 记录大号第 1 次正向胜场（总场次=2，forward=1，reverse_wins=0）
    _create_settled_raid(main_manor, alt_manor, created_at=now - timedelta(hours=2))

    # 大号第 2 次正向踢小号（第 3 场）-> 必须封锁掠夺、抓将与夺俘
    third_policy = evaluate_raid_anti_farm_policy(
        main_manor,
        alt_manor,
        is_attacker_victory=True,
        repeat_policy=RepeatLootPolicy(mode="normal"),
        now=now,
    )
    assert third_policy.pair_daily_limit_reached is True
    assert third_policy.allow_loot is False
    assert third_policy.allow_new_guest_capture is False
    assert third_policy.allow_third_party_capture is False
    assert third_policy.allow_winner_prestige_gain is False

    # 2) 正常「你踢我 1 次(赢) + 我反击踢你 1 次(赢)」双方合法各 1 局；第 3 局被拦截
    p_a, p_b = build_attacker_defender(
        django_user_model,
        attacker_username="af_sym_a",
        defender_username="af_sym_b",
    )
    _create_settled_raid(p_a, p_b, created_at=now - timedelta(hours=3))
    sym_second = evaluate_raid_anti_farm_policy(
        p_b,
        p_a,
        is_attacker_victory=True,
        repeat_policy=RepeatLootPolicy(mode="normal"),
        now=now - timedelta(hours=1),
    )
    assert sym_second.pair_daily_limit_reached is False
    assert sym_second.allow_loot is True
    assert sym_second.allow_winner_prestige_gain is True
    _create_settled_raid(p_b, p_a, created_at=now - timedelta(hours=1))
    sym_third = evaluate_raid_anti_farm_policy(
        p_a,
        p_b,
        is_attacker_victory=True,
        repeat_policy=RepeatLootPolicy(mode="normal"),
        now=now,
    )
    assert sym_third.pair_daily_limit_reached is True
    assert sym_third.allow_loot is False
    assert sym_third.allow_new_guest_capture is False


def test_raid_loot_soft_restriction_blocks_loot_prestige_capture_and_notifies(django_user_model):
    from accounts.anti_alt.restrictions import create_or_renew_soft_restriction
    from accounts.models import AntiAltSoftRestriction
    from gameplay.services.raid.combat.messaging import _send_raid_battle_messages

    attacker, defender = build_attacker_defender(
        django_user_model,
        attacker_username="af_soft_lock_atk",
        defender_username="af_soft_lock_def",
    )
    now = timezone.now()
    create_or_renew_soft_restriction(
        user_id_1=attacker.user_id,
        user_id_2=defender.user_id,
        restriction_type=AntiAltSoftRestriction.RestrictionType.RAID_LOOT_LOCK,
        now=now,
    )
    policy = evaluate_raid_anti_farm_policy(
        attacker,
        defender,
        is_attacker_victory=True,
        repeat_policy=RepeatLootPolicy(mode="normal"),
        now=now,
    )
    assert policy.allow_loot is False
    assert policy.allow_winner_prestige_gain is False
    assert policy.allow_salvage_reward is False
    assert policy.allow_new_guest_capture is False
    assert policy.allow_third_party_capture is False
    assert policy.prestige_block_reason == "soft_restriction_raid_loot_lock"

    run = RaidRun.objects.create(
        attacker=attacker,
        defender=defender,
        status=RaidRun.Status.RETURNING,
        is_attacker_victory=True,
        battle_rewards={"anti_farm": policy.to_reward_metadata()},
        loot_resources={},
        loot_items={},
        attacker_prestige_change=0,
        defender_prestige_change=0,
        battle_at=now,
        return_at=now,
    )
    _send_raid_battle_messages(run)
    att_mail = attacker.messages.order_by("-id").first()
    assert att_mail is not None
    assert "踢馆收益保护期" in att_mail.body
    assert att_mail.body.count("踢馆收益保护期") == 1

    # 反向 B -> A 同样拦截（对称性）
    reverse_policy = evaluate_raid_anti_farm_policy(
        defender,
        attacker,
        is_attacker_victory=True,
        repeat_policy=RepeatLootPolicy(mode="decay", loot_multiplier=0.5),
        now=now,
    )
    assert reverse_policy.allow_loot is False
    assert reverse_policy.allow_winner_prestige_gain is False
    assert reverse_policy.allow_new_guest_capture is False
    assert reverse_policy.prestige_block_reason == "soft_restriction_raid_loot_lock"

    # RAID_LOOT_LOCK 与 repeat_policy.mode == "decay" 并存时不得出现矛盾的“收益减半”提示
    decay_run = RaidRun.objects.create(
        attacker=defender,
        defender=attacker,
        status=RaidRun.Status.RETURNING,
        is_attacker_victory=True,
        battle_rewards={
            "loot_protection": {"mode": "decay", "multiplier": 0.5, "recent_looted_count_24h": 1},
            "anti_farm": reverse_policy.to_reward_metadata(),
        },
        loot_resources={},
        loot_items={},
        attacker_prestige_change=0,
        defender_prestige_change=0,
        battle_at=now,
        return_at=now,
    )
    _send_raid_battle_messages(decay_run)
    rev_mail = defender.messages.order_by("-id").first()
    assert rev_mail is not None
    assert "踢馆收益保护期" in rev_mail.body
    assert "连续被掠递减" not in rev_mail.body
