from __future__ import annotations

from datetime import timedelta
from uuid import uuid4

import pytest
from django.core.cache import cache
from django.urls import reverse
from django.utils import timezone

from gameplay.models import (
    ArenaLadderDailyRewardLog,
    ArenaLadderLineupSlot,
    ArenaLadderMatch,
    ArenaLadderParticipant,
    ArenaLadderSeason,
    BotProfile,
    ItemTemplate,
    Manor,
    Message,
)
from gameplay.selectors.arena.ladder import build_ladder_page_context, get_manor_ladder_official_title
from gameplay.services.arena.ladder_core import (
    ArenaLadderError,
    apply_ladder_fatigue_to_snapshot,
    buy_extra_ladder_challenge,
    challenge_ladder_opponent,
    ensure_participant_and_candidates,
    get_or_create_active_ladder_season,
    load_effective_lineup_teams,
    refresh_ladder_lineup_snapshots,
    save_ladder_lineup,
)
from gameplay.services.arena.ladder_rules import (
    compute_soft_reset_score,
    load_arena_ladder_rules,
    resolve_tier_for_score,
)
from gameplay.services.arena.ladder_settlement import settle_arena_ladder_daily, settle_expired_ladder_seasons
from gameplay.services.arena.ladder_virtual import sync_arena_ladder_virtual_pool
from gameplay.services.manor.core import get_manor
from gameplay.services.raid.map_search import search_manors_by_name
from gameplay.services.raid.utils import get_target_attack_block_reason
from guests.models import Guest, GuestArchetype, GuestRarity, GuestTemplate


@pytest.fixture(autouse=True)
def _clear_ladder_tier_cache():
    cache.clear()
    yield
    cache.clear()


def _make_guest(manor, *, key: str, level: int = 20, force: int = 120, hp_bonus: int = 500) -> Guest:
    tpl, _ = GuestTemplate.objects.get_or_create(
        key=key,
        defaults={
            "name": key,
            "archetype": GuestArchetype.MILITARY,
            "rarity": GuestRarity.BLUE,
            "base_attack": 30,
            "base_intellect": 15,
            "base_defense": 25,
            "base_agility": 20,
            "base_luck": 10,
            "base_hp": 1800,
        },
    )
    return Guest.objects.create(
        manor=manor,
        template=tpl,
        level=level,
        force=force,
        intellect=30,
        defense_stat=max(20, force // 2),
        agility=max(15, force // 3),
        luck=10,
        hp_bonus=hp_bonus,
        current_hp=5000,
    )


def _seed_reward_items() -> None:
    keys = [
        ("fangdajing", "放大镜"),
        ("experience_fruit", "经验果"),
        ("experience_peach", "经验桃子"),
        ("experience_pineapple", "经验菠萝"),
        ("experience_watermelon", "经验西瓜"),
        ("recruitment_speedup_card", "招募加速卡"),
        ("xisuidan", "洗髓丹"),
        ("chunqiu_coin", "春秋币"),
    ]
    for key, name in keys:
        ItemTemplate.objects.get_or_create(
            key=key,
            defaults={
                "name": name,
                "effect_type": ItemTemplate.EffectType.TOOL,
                "rarity": "blue",
                "tradeable": True,
                "is_usable": True,
            },
        )


@pytest.mark.django_db
def test_prestige_gate_and_homepage_official_title(django_user_model, django_capture_on_commit_callbacks):
    u1 = django_user_model.objects.create_user(username="ladder_low_prestige", password="password123")
    m1 = get_manor(u1)
    m1.prestige = 499
    m1.save(update_fields=["prestige"])

    assert get_manor_ladder_official_title(m1)["label"] == "平民"
    with pytest.raises(ArenaLadderError, match="500"):
        ensure_participant_and_candidates(m1)

    m1.prestige = 500
    m1.save(update_fields=["prestige"])
    # 满 500 声望但未入榜/初始 0 分时，主页官职仍保持初始「平民」
    assert get_manor_ladder_official_title(m1)["label"] == "平民"
    p1 = ensure_participant_and_candidates(m1)
    assert p1.score == 0
    assert get_manor_ladder_official_title(m1)["label"] == "平民"

    # 获得排位积分后晋升对应段位官职
    p1.score = 20
    p1.save(update_fields=["score"])
    from gameplay.services.arena.ladder_core import invalidate_manor_ladder_tier_cache

    with django_capture_on_commit_callbacks(execute=True):
        invalidate_manor_ladder_tier_cache(m1.id)
    assert get_manor_ladder_official_title(m1)["label"] == "亭侯"

    # 藩王需要 >= 2500 且 Top 50；初始 0 分，赛季末按 旧分 * 0.5 软重置
    rules = load_arena_ladder_rules()
    assert [t["name"] for t in rules["tiers"]] == ["亭侯", "县侯", "郡侯", "国公", "藩王"]
    assert rules["season"]["initial_score"] == 0
    assert rules["entry"]["daily_free_challenges"] == 6
    assert resolve_tier_for_score(2600, rank=50, rules=rules)["key"] == "wending"
    assert resolve_tier_for_score(2600, rank=50, rules=rules)["name"] == "藩王"
    assert resolve_tier_for_score(2600, rank=51, rules=rules)["key"] == "fangbo"
    assert resolve_tier_for_score(2600, rank=51, rules=rules)["name"] == "国公"
    assert compute_soft_reset_score(2800, rules=rules) == 1400
    assert compute_soft_reset_score(800, rules=rules) == 400
    assert compute_soft_reset_score(0, rules=rules) == 0


@pytest.mark.django_db
def test_atomic_snapshot_fixed_and_guest_loss_invalidation(django_user_model):
    user = django_user_model.objects.create_user(username="ladder_snap_user", password="password123")
    manor = get_manor(user)
    manor.prestige = 1200
    manor.save(update_fields=["prestige"])

    g1 = _make_guest(manor, key="snap_g1", level=30, force=200)
    g2 = _make_guest(manor, key="snap_g2", level=25, force=150)

    save_ladder_lineup(manor, side="attack", team1_guest_ids=[g1.id], team2_guest_ids=[g2.id])
    slot1 = ArenaLadderLineupSlot.objects.get(manor=manor, side="attack", team_no=1, slot_order=0)
    frozen_attack = slot1.snapshot["attack"]

    # 外部改动门客属性，不影响已固定的排位快照
    g1.force = 400
    g1.save(update_fields=["force"])
    slot1.refresh_from_db()
    assert slot1.snapshot["attack"] == frozen_attack

    # 手动同步最新属性快照后更新
    refresh_ladder_lineup_snapshots(manor, side="attack")
    slot1_new = ArenaLadderLineupSlot.objects.get(manor=manor, side="attack", team_no=1, slot_order=0)
    assert slot1_new.snapshot["attack"] > frozen_attack

    # 模拟失去门客（辞退/叛逃/被俘/献祭均为物理硬删除）
    g2.delete()
    t1, t2, invalidated = load_effective_lineup_teams(manor.id, side="attack", max_guests=20, max_per_team=13)
    assert len(t1) == 1
    assert len(t2) == 0
    assert invalidated == 1


@pytest.mark.django_db
def test_fatigue_debuff_and_two_team_wheel_battle_with_revenge_and_extra_buy(django_user_model):
    u_atk = django_user_model.objects.create_user(username="ladder_atk", password="password123")
    u_def = django_user_model.objects.create_user(username="ladder_def", password="password123")
    m_atk = get_manor(u_atk)
    m_def = get_manor(u_def)
    for m in (m_atk, m_def):
        m.prestige = 2000
        m.action_points = 500
        m.arena_coins = 100
        m.save(update_fields=["prestige", "action_points", "arena_coins"])

    # 攻方强，守方一队弱、二队中，触发第一战获胜 -> 带疲敝迎战守方二队
    a1 = _make_guest(m_atk, key="atk_1", level=50, force=420, hp_bonus=2000)
    a2 = _make_guest(m_atk, key="atk_2", level=45, force=380, hp_bonus=1500)
    d1 = _make_guest(m_def, key="def_1", level=12, force=50, hp_bonus=100)
    d2 = _make_guest(m_def, key="def_2", level=15, force=60, hp_bonus=100)

    save_ladder_lineup(m_atk, side="attack", team1_guest_ids=[a1.id], team2_guest_ids=[a2.id])
    save_ladder_lineup(m_atk, side="defense", team1_guest_ids=[a1.id], team2_guest_ids=[a2.id])
    save_ladder_lineup(m_def, side="attack", team1_guest_ids=[d1.id], team2_guest_ids=[d2.id])
    save_ladder_lineup(m_def, side="defense", team1_guest_ids=[d1.id], team2_guest_ids=[d2.id])

    # 校验疲敝 debuff 数值生效
    base_snap = ArenaLadderLineupSlot.objects.get(manor=m_atk, side="attack", team_no=1, slot_order=0).snapshot
    fatigued = apply_ladder_fatigue_to_snapshot(base_snap)
    assert fatigued["attack"] < base_snap["attack"]
    assert fatigued["defense"] < base_snap["defense"]
    assert fatigued["agility"] < base_snap["agility"]

    p_atk = ensure_participant_and_candidates(m_atk)
    p_def = ensure_participant_and_candidates(m_def)
    p_def.score = 1300
    p_def.tier_key = "xiaowei"
    p_def.save(update_fields=["score", "tier_key"])
    p_atk.candidate_manor_ids = [m_def.id]
    p_atk.save(update_fields=["candidate_manor_ids"])

    token = uuid4()
    result = challenge_ladder_opponent(m_atk, target_manor_id=m_def.id, action_token=token)
    assert result["attacker_won"] is True
    assert result["attacker_score_delta"] > 0
    assert result["defender_score_delta"] < 0
    assert len(result["bouts"]) >= 2
    assert result["bouts"][1]["attacker_fatigued"] is True

    # 幂等重放不重复扣行动力或二次改分
    replay = challenge_ladder_opponent(m_atk, target_manor_id=m_def.id, action_token=token)
    assert replay["match_id"] == result["match_id"]
    m_atk.refresh_from_db()
    assert m_atk.action_points == 480

    # 守方反手复仇（消耗次数与 20 行动力，加强守方后复仇成功拿额外加分）
    d_strong1 = _make_guest(m_def, key="def_rev_1", level=80, force=900, hp_bonus=5000)
    d_strong2 = _make_guest(m_def, key="def_rev_2", level=80, force=900, hp_bonus=5000)
    save_ladder_lineup(m_def, side="attack", team1_guest_ids=[d_strong1.id], team2_guest_ids=[d_strong2.id])

    revenge_res = challenge_ladder_opponent(m_def, revenge_match_id=result["match_id"], action_token=uuid4())
    assert revenge_res["is_revenge"] is True
    assert revenge_res["attacker_won"] is True
    # 守方分远高于 0 分起步的攻方，普通胜触发下限 8 分，复仇 +25% 应获得 10 分
    assert revenge_res["attacker_score_delta"] >= 10
    m_def.refresh_from_db()
    assert m_def.action_points == 480

    # 同一场战败不能二次复仇
    with pytest.raises(ArenaLadderError, match="已经发起过复仇"):
        challenge_ladder_opponent(m_def, revenge_match_id=result["match_id"], action_token=uuid4())

    # 补买次数：每日基本 6 次（已消耗 1 次），第 1 次 20 角斗币（剩 6 次），第 2 次 30 角斗币（剩 7 次），第 3 次拒绝
    b1 = buy_extra_ladder_challenge(m_atk)
    assert b1["cost_coins"] == 20
    assert b1["remaining_challenges"] == 6
    b2 = buy_extra_ladder_challenge(m_atk)
    assert b2["cost_coins"] == 30
    assert b2["remaining_challenges"] == 7
    with pytest.raises(ArenaLadderError, match="最多额外购买 2 次"):
        buy_extra_ladder_challenge(m_atk)
    m_atk.refresh_from_db()
    assert m_atk.arena_coins == 50


@pytest.mark.django_db
def test_high_tier_hides_lineup_and_low_tier_shows_lineup(django_user_model):
    u_me = django_user_model.objects.create_user(username="ladder_viewer", password="password123")
    u_low = django_user_model.objects.create_user(username="ladder_low_opp", password="password123")
    u_high = django_user_model.objects.create_user(username="ladder_high_opp", password="password123")
    m_me, m_low, m_high = get_manor(u_me), get_manor(u_low), get_manor(u_high)
    for m in (m_me, m_low, m_high):
        m.prestige = 3000
        m.save(update_fields=["prestige"])

    g_low = _make_guest(m_low, key="vis_low")
    g_high = _make_guest(m_high, key="vis_high")
    save_ladder_lineup(m_low, side="defense", team1_guest_ids=[g_low.id], team2_guest_ids=[])
    save_ladder_lineup(m_high, side="defense", team1_guest_ids=[g_high.id], team2_guest_ids=[])

    p_me = ensure_participant_and_candidates(m_me)
    p_low = ensure_participant_and_candidates(m_low)
    p_high = ensure_participant_and_candidates(m_high)
    p_low.tier_key = "zhuhou"
    p_low.score = 1700
    p_low.save(update_fields=["tier_key", "score"])
    p_high.tier_key = "fangbo"
    p_high.score = 2100
    p_high.save(update_fields=["tier_key", "score"])

    p_me.candidate_manor_ids = [m_low.id, m_high.id]
    p_me.save(update_fields=["candidate_manor_ids"])

    ctx = build_ladder_page_context(m_me)
    by_id = {c["manor_id"]: c for c in ctx["candidates"]}
    assert by_id[m_low.id]["hide_lineup"] is False
    assert len(by_id[m_low.id]["defense_team1"]) == 1
    assert by_id[m_high.id]["hide_lineup"] is True
    assert by_id[m_high.id]["defense_team1"] == []
    assert by_id[m_high.id]["defense_power"] is None


@pytest.mark.django_db
def test_daily_settlement_requires_3_wins_nonbound_and_season_soft_reset(django_user_model):
    _seed_reward_items()
    now = timezone.now()
    yesterday = timezone.localdate(now) - timedelta(days=1)
    yesterday_dt = timezone.make_aware(
        timezone.datetime.combine(yesterday, timezone.datetime.min.time()) + timedelta(hours=12),
        timezone.get_current_timezone(),
    )

    u_win = django_user_model.objects.create_user(username="ladder_daily_3wins", password="password123")
    u_two = django_user_model.objects.create_user(username="ladder_daily_2wins", password="password123")
    u_opp = django_user_model.objects.create_user(username="ladder_daily_opp", password="password123")
    m_win, m_two, m_opp = get_manor(u_win), get_manor(u_two), get_manor(u_opp)
    for m in (m_win, m_two, m_opp):
        m.prestige = 5000
        m.save(update_fields=["prestige"])

    season = get_or_create_active_ladder_season(now=now)
    ArenaLadderParticipant.objects.create(
        season=season,
        manor=m_win,
        score=2200,
        peak_score=2200,
        tier_key="fangbo",
        peak_tier_key="fangbo",
        matches_played=3,
        wins=3,
    )
    ArenaLadderParticipant.objects.create(
        season=season,
        manor=m_two,
        score=1300,
        peak_score=1300,
        tier_key="xiaowei",
        peak_tier_key="xiaowei",
        matches_played=2,
        wins=2,
    )

    # 写入昨日胜场记录（3 胜 vs 2 胜）
    for _ in range(3):
        m_row = ArenaLadderMatch.objects.create(
            season=season, attacker_manor=m_win, defender_manor=m_opp, attacker_won=True
        )
        ArenaLadderMatch.objects.filter(pk=m_row.pk).update(created_at=yesterday_dt)
    for _ in range(2):
        m_row = ArenaLadderMatch.objects.create(
            season=season, attacker_manor=m_two, defender_manor=m_opp, attacker_won=True
        )
        ArenaLadderMatch.objects.filter(pk=m_row.pk).update(created_at=yesterday_dt)

    res1 = settle_arena_ladder_daily(target_date=yesterday, now=now)
    assert res1["rewarded"] == 1
    # 重复执行严格幂等
    res2 = settle_arena_ladder_daily(target_date=yesterday, now=now)
    assert res2["skipped"] is True

    m_win.refresh_from_db()
    assert m_win.arena_coins == 30  # 方伯 30 角斗币直发
    assert ArenaLadderDailyRewardLog.objects.filter(manor=m_win).count() == 1
    assert not ArenaLadderDailyRewardLog.objects.filter(manor=m_two).exists()

    reward_mail = Message.objects.filter(manor=m_win, kind=Message.Kind.REWARD).latest("id")
    assert reward_mail.attachments["resources"]["silver"] == 100000
    assert reward_mail.attachments["items"]["fangdajing"] == 5
    assert reward_mail.attachments["items"]["recruitment_speedup_card"] == 1
    assert reward_mail.attachments["items"]["experience_fruit"] == 15
    assert "bound_items" not in reward_mail.attachments

    # 触发 45 天赛季结算与软重置
    season.ends_at = now - timedelta(minutes=1)
    season.save(update_fields=["ends_at"])
    s_res = settle_expired_ladder_seasons(now=now)
    assert s_res["settled_seasons"] == 1
    assert s_res["rewarded_players"] == 2

    season.refresh_from_db()
    assert season.status == ArenaLadderSeason.Status.SETTLED
    next_season = ArenaLadderSeason.objects.get(season_number=season.season_number + 1)
    assert next_season.status == ArenaLadderSeason.Status.ACTIVE

    p_win_next = ArenaLadderParticipant.objects.get(season=next_season, manor=m_win)
    # 2200 软重置为 2200 * 0.5 = 1100（现行校尉门槛 600~1199，落在校尉段）
    assert p_win_next.score == 1100
    assert p_win_next.tier_key == "xiaowei"

    # 赛季奖励邮件全部非绑定
    season_mail = Message.objects.filter(manor=m_win, kind=Message.Kind.REWARD).latest("id")
    assert "bound_items" not in season_mail.attachments
    assert season_mail.attachments["items"]["experience_watermelon"] >= 2


@pytest.mark.django_db
def test_virtual_player_ladder_pool_and_map_raid_isolation(django_user_model):
    # 准备一名普通地图 Bot
    u_ord = django_user_model.objects.create_user(username="ord_bot_for_ladder", password="password123")
    m_ord = get_manor(u_ord)
    m_ord.prestige = 3000
    m_ord.save(update_fields=["prestige"])
    _make_guest(m_ord, key="ord_bot_g1", level=20)
    _make_guest(m_ord, key="ord_bot_g2", level=20)
    now = timezone.now()
    BotProfile.objects.create(
        manor=m_ord,
        archetype=BotProfile.Archetype.BALANCED,
        state=BotProfile.State.ACTIVE,
        prestige_band="middle",
        target_prestige_band="middle",
        current_prestige_band="middle",
        growth_seed=77,
        next_growth_at=now + timedelta(hours=1),
        abandon_at=now + timedelta(days=30),
        retire_at=now + timedelta(days=60),
    )

    summary = sync_arena_ladder_virtual_pool(
        now=now,
        creation_batch_limit=4,
        sync_batch_limit=4,
        simulation_pairs=2,
    )
    assert summary["enrolled_ordinary"] == 1
    assert summary["created_dedicated"] == 4
    assert summary["grown_dedicated"] >= 1
    assert summary["synced_lineups"] >= 4

    dedicated_profile = BotProfile.objects.filter(is_ladder_dedicated=True).select_related("manor").first()
    assert dedicated_profile is not None
    assert dedicated_profile.manor.coordinate_x == 0
    assert dedicated_profile.manor.coordinate_y == 0

    # 验证排位专属宿敌绝不可被大地图搜到或踢馆俘虏，且虚拟互打绝不影响真人分数
    u_human = django_user_model.objects.create_user(username="raid_searcher", password="password123")
    m_human = get_manor(u_human)
    m_human.prestige = 2000
    m_human.save(update_fields=["prestige"])
    p_human = ensure_participant_and_candidates(m_human)
    sync_arena_ladder_virtual_pool(
        now=now,
        creation_batch_limit=0,
        sync_batch_limit=0,
        simulation_pairs=10,
    )
    p_human.refresh_from_db()
    assert p_human.score == 0
    assert p_human.matches_played == 0
    search_hits = search_manors_by_name(m_human, dedicated_profile.manor.name)
    assert all(hit["id"] != dedicated_profile.manor.id for hit in search_hits)
    assert "不可在大地图踢馆" in get_target_attack_block_reason(dedicated_profile.manor)


@pytest.mark.django_db
def test_arena_ladder_page_and_home_sidebar_render(client, django_user_model, django_capture_on_commit_callbacks):
    user = django_user_model.objects.create_user(username="ladder_ui_user", password="password123")
    manor = get_manor(user)
    manor.prestige = 100
    manor.save(update_fields=["prestige"])

    client.force_login(user)
    home_resp = client.get(reverse("home"))
    assert home_resp.status_code == 200
    assert "平民" in home_resp.content.decode("utf-8")

    ladder_resp = client.get(reverse("gameplay:arena_ladder"))
    assert ladder_resp.status_code == 200
    assert "500" in ladder_resp.content.decode("utf-8")

    manor.prestige = 800
    manor.save(update_fields=["prestige"])
    g1 = _make_guest(manor, key="ui_g1")
    g2 = _make_guest(manor, key="ui_g2")

    opp_user = django_user_model.objects.create_user(username="ladder_ui_opp", password="password123")
    opp_manor = get_manor(opp_user)
    opp_manor.prestige = 800
    opp_manor.save(update_fields=["prestige"])
    g_opp = _make_guest(opp_manor, key="ui_opp_g1")
    save_ladder_lineup(opp_manor, side="defense", team1_guest_ids=[g_opp.id], team2_guest_ids=[])
    ensure_participant_and_candidates(opp_manor)

    # 满 500 声望首次直接 GET 群雄逐鹿页面即默认自动入驻并匹配对手，无「入驻本季」按钮
    ladder_resp_auto = client.get(reverse("gameplay:arena_ladder"))
    assert ladder_resp_auto.status_code == 200
    html_auto = ladder_resp_auto.content.decode("utf-8")
    assert "入驻本季排位并匹配对手" not in html_auto
    assert ArenaLadderParticipant.objects.filter(manor=manor).exists()
    assert "总上限 20 人" in html_auto
    assert "单队上限 14 人" in html_auto
    assert "/ 14 人" in html_auto

    # 全段位统一编制：单队最多 14 名门客、总计最多 20 名门客；支持 14+6 非对称双队布阵
    extra_guests = [_make_guest(manor, key=f"ui_g_extra_{idx}") for idx in range(3, 23)]
    all_guests = [g1, g2, *extra_guests]
    with pytest.raises(ArenaLadderError, match="单队最多上阵 14 名门客"):
        save_ladder_lineup(
            manor,
            side="attack",
            team1_guest_ids=[g.id for g in all_guests[:15]],
            team2_guest_ids=[all_guests[15].id],
        )
    with pytest.raises(ArenaLadderError, match="最多选择 20 名门客"):
        save_ladder_lineup(
            manor,
            side="attack",
            team1_guest_ids=[g.id for g in all_guests[:14]],
            team2_guest_ids=[g.id for g in all_guests[14:21]],
        )
    saved_full = save_ladder_lineup(
        manor,
        side="attack",
        team1_guest_ids=[g.id for g in all_guests[:14]],
        team2_guest_ids=[g.id for g in all_guests[14:20]],
    )
    assert saved_full["total_count"] == 20
    assert saved_full["team1_count"] == 14
    assert saved_full["team2_count"] == 6

    post_resp = client.post(
        reverse("gameplay:arena_ladder_save_lineup"),
        {"side": "attack", "team1_guest_ids": [g1.id], "team2_guest_ids": [g2.id]},
    )
    assert post_resp.status_code == 302

    ladder_resp2 = client.get(reverse("gameplay:arena_ladder"))
    assert ladder_resp2.status_code == 200
    html = ladder_resp2.content.decode("utf-8")
    assert "亭侯" in html
    assert "藩王需 ≥2500 分且前 50 名" in html
    assert "群雄逐鹿" in html
    assert "剩余 6 / 6 次" in html
    assert "全服群雄榜" in html
    assert "前 10 名" in html
    assert "庄园名：" in html
    assert "ladder-opp-name" in html
    assert "ladder-opp-card" in html
    assert "击败 +20 分" in html
    assert "当前段位日结奖励" not in html
    assert "免费刷新对手（剩" in html
    assert "刷新对手（剩余" not in html
    assert "排名越靠前涨幅越高" not in html
    assert "悬停头像查看名称" not in html
    assert "同步拍摄所有已选门客" not in html
    assert "保存进攻/防守阵容快照后门客属性将固定。" in html
    assert "同步最新属性快照" not in html
    assert "同步门客最新属性" in html
    assert html.count("*保存快照后门客属性将固定，若需要更新请点击同步") == 2
    assert "tw-btn-add" in html
    assert "补买 1 次挑战（20 角斗币）" in html
    # 排行榜在页面顶端，阶段奖励在最底端且默认折叠
    assert html.index("全服群雄榜") < html.index("候选挑战对手")
    assert html.index("近期战报与复仇") < html.index("段位阶梯、每日奖励与赛季大奖")
    assert "赛季结算全服冲榜额外大奖" in html
    assert '<details class="tw-panel ladder-rewards-collapse">' in html
    assert "ladder-leaderboard-scroll" in html
    assert "共 4 名" in html
    assert "战力" not in html
    assert "有效门客" not in html
    assert "全部非绑定" not in html
    assert "旧分×0.5" not in html
    # 门客通过悬停提示展示名称（不平铺文字）
    assert 'data-ladder-tip="' in html
    # 初始入榜积分为 0，主页侧栏仍为纯文字「平民」（不带徽章样式）
    participant = ArenaLadderParticipant.objects.get(manor=manor)
    assert participant.score == 0

    home_resp2 = client.get(reverse("home"))
    assert home_resp2.status_code == 200
    home_html2 = home_resp2.content.decode("utf-8")
    assert "<label>你的官职：</label> <span>平民</span>" in home_html2

    # 赢得积分后主页侧栏晋升纯文字「亭侯」（不带徽章样式）
    participant.score = 20
    participant.save(update_fields=["score"])
    from gameplay.services.arena.ladder_core import invalidate_manor_ladder_tier_cache

    with django_capture_on_commit_callbacks(execute=True):
        invalidate_manor_ladder_tier_cache(manor.id)
    home_resp3 = client.get(reverse("home"))
    assert home_resp3.status_code == 200
    home_html3 = home_resp3.content.decode("utf-8")
    assert "<label>你的官职：</label> <span>亭侯</span>" in home_html3


@pytest.mark.django_db
def test_defender_can_view_ladder_battle_report_with_defender_perspective(client, django_user_model):
    u_atk = django_user_model.objects.create_user(username="ladder_rpt_atk", password="password123")
    u_def = django_user_model.objects.create_user(username="ladder_rpt_def", password="password123")
    u_other = django_user_model.objects.create_user(username="ladder_rpt_other", password="password123")
    m_atk, m_def = get_manor(u_atk), get_manor(u_def)
    get_manor(u_other)
    for m in (m_atk, m_def):
        m.prestige = 1200
        m.save(update_fields=["prestige"])

    g_a1 = _make_guest(m_atk, key="rpt_a1", level=18)
    g_a2 = _make_guest(m_atk, key="rpt_a2", level=16)
    g_d1 = _make_guest(m_def, key="rpt_d1", level=15)
    g_d2 = _make_guest(m_def, key="rpt_d2", level=14)
    save_ladder_lineup(m_atk, side="attack", team1_guest_ids=[g_a1.id], team2_guest_ids=[g_a2.id])
    save_ladder_lineup(m_def, side="defense", team1_guest_ids=[g_d1.id], team2_guest_ids=[g_d2.id])

    p_atk = ensure_participant_and_candidates(m_atk)
    ensure_participant_and_candidates(m_def)
    p_atk.candidate_manor_ids = [m_def.id]
    p_atk.save(update_fields=["candidate_manor_ids"])

    res = challenge_ladder_opponent(m_atk, target_manor_id=m_def.id)
    assert res["bouts"]
    report_id = res["bouts"][0]["report_id"]

    # 攻方可正常查看战报，无来源时按战报类型回落到群雄逐鹿而非强制消息列表
    client.force_login(u_atk)
    r_atk = client.get(reverse("battle:report_detail", args=[report_id]))
    assert r_atk.status_code == 200
    atk_html = r_atk.content.decode("utf-8")
    assert f'href="{reverse("gameplay:arena_ladder")}"' in atk_html
    assert "返回上一页" in atk_html

    # 携带同源 Referer 时返回之前的具体页面（含查询参数）
    r_from_trial = client.get(
        reverse("battle:report_detail", args=[report_id]),
        HTTP_REFERER="http://testserver/manor/arena/trial/?floor=5",
    )
    assert r_from_trial.status_code == 200
    assert 'href="/manor/arena/trial/?floor=5"' in r_from_trial.content.decode("utf-8")

    # 恶意跨站 Referer 会被安全拦截并回落到站内对应页面
    r_evil_ref = client.get(
        reverse("battle:report_detail", args=[report_id]),
        HTTP_REFERER="https://evil.example/phish",
    )
    assert r_evil_ref.status_code == 200
    evil_html = r_evil_ref.content.decode("utf-8")
    assert "evil.example" not in evil_html
    assert f'href="{reverse("gameplay:arena_ladder")}"' in evil_html

    # 防守方同样可以正常查看战报（不再 404）且视角识别为防守方
    client.force_login(u_def)
    r_def = client.get(reverse("battle:report_detail", args=[report_id]))
    assert r_def.status_code == 200
    assert "群雄逐鹿" in r_def.content.decode("utf-8")

    # 无关第三方玩家不可偷看战报
    client.force_login(u_other)
    r_other = client.get(reverse("battle:report_detail", args=[report_id]))
    assert r_other.status_code == 404


@pytest.mark.django_db
def test_daily_settlement_uses_previous_season_on_season_rollover(django_user_model):
    _seed_reward_items()
    now = timezone.now()
    yesterday = timezone.localdate(now) - timedelta(days=1)
    yesterday_dt = timezone.make_aware(
        timezone.datetime.combine(yesterday, timezone.datetime.min.time()) + timedelta(hours=18),
        timezone.get_current_timezone(),
    )

    u_king = django_user_model.objects.create_user(username="ladder_rollover_king", password="password123")
    u_opp = django_user_model.objects.create_user(username="ladder_rollover_opp", password="password123")
    m_king, m_opp = get_manor(u_king), get_manor(u_opp)
    m_king.prestige = 5000
    m_king.save(update_fields=["prestige"])

    season1 = get_or_create_active_ladder_season(now=yesterday_dt)
    ArenaLadderParticipant.objects.create(
        season=season1,
        manor=m_king,
        score=2600,
        peak_score=2600,
        tier_key="wending",
        peak_tier_key="wending",
        matches_played=5,
        wins=5,
    )
    for _ in range(3):
        row = ArenaLadderMatch.objects.create(
            season=season1, attacker_manor=m_king, defender_manor=m_opp, attacker_won=True
        )
        ArenaLadderMatch.objects.filter(pk=row.pk).update(created_at=yesterday_dt)

    # 先触发 00:00 赛季结算，将玩家软重置到 S2（1800 诸侯）
    season1.ends_at = now - timedelta(seconds=10)
    season1.save(update_fields=["ends_at"])
    settle_expired_ladder_seasons(now=now)
    m_king.refresh_from_db()
    coins_after_season = m_king.arena_coins

    # 随后再跑昨日日结，应仍按昨日 S1 的问鼎段位（+50 角斗币）准确发奖
    daily_res = settle_arena_ladder_daily(target_date=yesterday, now=now)
    assert daily_res["rewarded"] == 1
    m_king.refresh_from_db()
    assert m_king.arena_coins == coins_after_season + 50
    log = ArenaLadderDailyRewardLog.objects.get(manor=m_king)
    assert log.tier_key == "wending"


@pytest.mark.django_db
def test_wending_boundary_reconciles_when_pushed_out_of_top_50(django_user_model):
    from gameplay.services.arena.ladder_core import reconcile_wending_tier_boundary

    season = get_or_create_active_ladder_season()
    participants = []
    for i in range(51):
        u = django_user_model.objects.create_user(username=f"ladder_top50_{i}", password="password123")
        m = get_manor(u)
        score = 2500 + (51 - i) * 5
        p = ArenaLadderParticipant.objects.create(
            season=season,
            manor=m,
            score=score,
            peak_score=score,
            tier_key="wending",
            peak_tier_key="wending",
        )
        participants.append(p)

    changed = reconcile_wending_tier_boundary(season)
    assert changed == 1
    # 前 50 名保持问鼎，第 51 名立即回落方伯
    participants[49].refresh_from_db()
    participants[50].refresh_from_db()
    assert participants[49].tier_key == "wending"
    assert participants[50].tier_key == "fangbo"


@pytest.mark.django_db
def test_fatigue_debuff_scales_force_intellect_and_excludes_boss_templates():
    from gameplay.services.arena.ladder_core import apply_ladder_fatigue_to_snapshot
    from gameplay.services.arena.ladder_virtual import _eligible_guest_templates_by_rarity

    snap = {
        "attack": 1000,
        "attack_attribute_component": 500,
        "force": 400,
        "intellect": 300,
        "defense": 600,
        "defense_stat": 200,
        "max_hp": 5000,
        "current_hp": 4000,
        "agility": 200,
    }
    debuffed = apply_ladder_fatigue_to_snapshot(snap)
    assert debuffed["attack"] < snap["attack"]
    assert debuffed["force"] < snap["force"]
    assert debuffed["intellect"] < snap["intellect"]
    assert debuffed["defense"] < snap["defense"]
    assert debuffed["agility"] < snap["agility"]

    GuestTemplate.objects.create(
        key="ladder_rec_normal",
        name="可招剑客",
        rarity=GuestRarity.BLUE,
        archetype=GuestArchetype.MILITARY,
        recruitable=True,
        is_world_unique=False,
    )
    GuestTemplate.objects.create(
        key="ladder_unrec_boss",
        name="副本秘境大魔头",
        rarity=GuestRarity.ORANGE,
        archetype=GuestArchetype.MILITARY,
        recruitable=False,
        is_world_unique=False,
    )
    by_rarity = _eligible_guest_templates_by_rarity()
    all_keys = {t.key for pool in by_rarity.values() for t in pool}
    assert "ladder_rec_normal" in all_keys
    assert "ladder_unrec_boss" not in all_keys


@pytest.mark.django_db
def test_dedicated_rival_compliant_gears_skills_xisuidan_and_power_cap(django_user_model):
    import random

    from gameplay.services.arena.ladder_virtual import (
        LadderRealBenchmark,
        _eligible_gear_templates_by_slot,
        _eligible_guest_templates_by_rarity,
        _eligible_skills,
        _grow_single_dedicated_rival,
    )
    from guests.models import GearItem, GearSlot, GearTemplate, GuestSkill, Skill

    u = django_user_model.objects.create_user(username="ladder_rival_growth_check", password="password123")
    manor = get_manor(u)
    guest = _make_guest(manor, key="rival_g1", level=15, force=90)

    # 准备合法低级鞋/饰品/器械 与 越级 80 级橙武器
    GearTemplate.objects.create(
        key="test_w_lv10",
        name="精铁剑",
        slot=GearSlot.WEAPON,
        rarity=GuestRarity.GREEN,
        required_level=10,
        attack_bonus=30,
    )
    high_weapon = GearTemplate.objects.create(
        key="test_w_lv80",
        name="霸王神剑",
        slot=GearSlot.WEAPON,
        rarity=GuestRarity.ORANGE,
        required_level=80,
        attack_bonus=500,
    )
    GearTemplate.objects.create(
        key="test_shoes_lv10",
        name="快步履",
        slot=GearSlot.SHOES,
        rarity=GuestRarity.GREEN,
        required_level=10,
        defense_bonus=15,
    )
    GearTemplate.objects.create(
        key="test_orn_lv10",
        name="青玉佩",
        slot=GearSlot.ORNAMENT,
        rarity=GuestRarity.GREEN,
        required_level=10,
        defense_bonus=10,
    )
    GearTemplate.objects.create(
        key="test_dev_lv10",
        name="连弩机",
        slot=GearSlot.DEVICE,
        rarity=GuestRarity.GREEN,
        required_level=10,
        attack_bonus=20,
    )
    # 故意先给 15 级门客穿一件违规的 80 级橙武，验证会自动卸下替换为合规装
    GearItem.objects.create(manor=manor, guest=guest, template=high_weapon)
    guest.attack_bonus = 500
    guest.save(update_fields=["attack_bonus"])

    low_skill = Skill.objects.create(
        key="test_sk_low",
        name="基础剑法",
        rarity=GuestRarity.GREEN,
        required_level=1,
        required_force=10,
    )
    high_skill = Skill.objects.create(
        key="test_sk_high",
        name="绝世神功",
        rarity=GuestRarity.ORANGE,
        required_level=80,
        required_force=600,
    )
    for sk in (low_skill, high_skill):
        ItemTemplate.objects.create(
            key=f"book_{sk.key}",
            name=f"{sk.name}秘籍",
            effect_type=ItemTemplate.EffectType.SKILL_BOOK,
            rarity=sk.rarity,
            tradeable=True,
            is_usable=True,
            effect_payload={"skill_key": sk.key},
        )

    # 设定极低战力上限基准（确保护栏生效，不会超标升级）
    low_cap_benchmark = LadderRealBenchmark(
        sample_count=5,
        p50_guest_count=10,
        p90_guest_count=10,
        p50_avg_level=15,
        p90_avg_level=15,
        p98_avg_level=15,
        p50_high_rarity_ratio=0.1,
        p90_high_rarity_ratio=0.1,
        p50_guest_power=300,
        p90_guest_power=300,
        p98_guest_power=300,
        p50_xisuidan=0.0,
        p90_xisuidan=0.0,
        p50_gear_count=6.0,
        p90_gear_count=8.0,
    )

    _grow_single_dedicated_rival(
        manor_id=manor.id,
        quantile=0.75,
        benchmark=low_cap_benchmark,
        templates_by_rarity=_eligible_guest_templates_by_rarity(),
        gears_by_slot=_eligible_gear_templates_by_slot(),
        skill_pool=_eligible_skills(),
        catchup_ratio=0.3,
        rng=random.Random(42),
    )

    guest.refresh_from_db()
    worn_items = list(GearItem.objects.filter(guest=guest).select_related("template"))
    worn_keys = {item.template.key for item in worn_items}
    worn_by_slot = {item.template.slot: item.template for item in worn_items}
    # 越级 80 级橙武已被清理替换为合规 10 级绿装，且鞋子槽位成功穿上合规 10 级绿装
    assert high_weapon.key not in worn_keys
    assert GearSlot.WEAPON in worn_by_slot
    assert worn_by_slot[GearSlot.WEAPON].rarity == GuestRarity.GREEN
    assert worn_by_slot[GearSlot.WEAPON].required_level <= guest.level
    assert GearSlot.SHOES in worn_by_slot
    assert worn_by_slot[GearSlot.SHOES].rarity == GuestRarity.GREEN
    assert worn_by_slot[GearSlot.SHOES].required_level <= guest.level
    # 未越级学习 80 级技能，学到的是合规低级技能
    learned_keys = set(GuestSkill.objects.filter(guest=guest).values_list("skill__key", flat=True))
    assert high_skill.key not in learned_keys
    assert low_skill.key in learned_keys

    # 提高基准到后期满配（85 级 + 洗髓 3 次 + 高战力目标），验证会自动升级、换高品武器并执行洗髓
    guest.level = 85
    guest.force = 700
    guest.save(update_fields=["level", "force"])
    high_benchmark = LadderRealBenchmark(
        sample_count=10,
        p50_guest_count=12,
        p90_guest_count=18,
        p50_avg_level=80,
        p90_avg_level=90,
        p98_avg_level=95,
        p50_high_rarity_ratio=0.4,
        p90_high_rarity_ratio=0.8,
        p50_guest_power=4000,
        p90_guest_power=8000,
        p98_guest_power=10000,
        p50_xisuidan=2.0,
        p90_xisuidan=5.0,
        p50_gear_count=7.0,
        p90_gear_count=9.0,
    )
    _grow_single_dedicated_rival(
        manor_id=manor.id,
        quantile=0.95,
        benchmark=high_benchmark,
        templates_by_rarity=_eligible_guest_templates_by_rarity(),
        gears_by_slot=_eligible_gear_templates_by_slot(),
        skill_pool=_eligible_skills(),
        catchup_ratio=0.3,
        rng=random.Random(99),
    )
    guest.refresh_from_db()
    worn_items_after = list(GearItem.objects.filter(guest=guest).select_related("template"))
    worn_keys_after = {item.template.key for item in worn_items_after}
    assert high_weapon.key in worn_keys_after
    assert "test_orn_lv10" in worn_keys_after
    worn_devices_after = [item.template for item in worn_items_after if item.template.slot == GearSlot.DEVICE]
    assert worn_devices_after
    assert all(int(tpl.required_level) <= guest.level for tpl in worn_devices_after)
    assert guest.xisuidan_used >= 1


@pytest.mark.django_db
def test_virtual_rivals_exclude_and_purge_boss_and_non_book_skills(django_user_model):
    import random

    from gameplay.services.arena.ladder_virtual import (
        LadderRealBenchmark,
        _eligible_gear_templates_by_slot,
        _eligible_guest_templates_by_rarity,
        _eligible_skills,
        _grow_single_dedicated_rival,
        sync_virtual_participant_lineup,
    )
    from guests.models import GuestSkill, Skill

    u = django_user_model.objects.create_user(username="ladder_boss_skill_guard", password="password123")
    manor = get_manor(u)
    guest = _make_guest(manor, key="rival_skill_guard_g1", level=50, force=220)

    valid_skill, _ = Skill.objects.get_or_create(
        key="valid_book_skill_test",
        defaults={"name": "正统剑法", "rarity": GuestRarity.BLUE, "required_level": 10, "required_force": 50},
    )
    ItemTemplate.objects.get_or_create(
        key="book_valid_book_skill_test",
        defaults={
            "name": "正统剑法秘籍",
            "effect_type": ItemTemplate.EffectType.SKILL_BOOK,
            "rarity": "blue",
            "tradeable": True,
            "is_usable": True,
            "effect_payload": {"skill_key": valid_skill.key},
        },
    )

    illegal_specs = [
        ("zhanlong_dust_ruse", "疑兵扬尘", GuestRarity.PURPLE),
        ("zhanlong_bridge_tiger_dragon_roar", "虎啸龙吟", GuestRarity.ORANGE),
        ("kunlun_xuanyuan_sword", "轩辕圣剑", GuestRarity.ORANGE),
        ("chongyang_plague_aura", "疫气弥漫", GuestRarity.ORANGE),
        ("surname_li_elai_last_stand", "恶煞死战", GuestRarity.ORANGE),
        ("future_event_unbooked_boss_skill", "未来副本神技", GuestRarity.ORANGE),
    ]
    illegal_skills = {}
    for sk_key, sk_name, sk_rarity in illegal_specs:
        sk_obj, _ = Skill.objects.get_or_create(
            key=sk_key,
            defaults={"name": sk_name, "rarity": sk_rarity, "required_level": 0},
        )
        illegal_skills[sk_key] = sk_obj

    eligible_keys = {s.key for s in _eligible_skills()}
    assert valid_skill.key in eligible_keys
    for sk_key in illegal_skills:
        assert sk_key not in eligible_keys

    # 故意先给宿敌门客挂上历史遗留的 BOSS 技能与无技能书技能，验证会自动清理并替换为合规技能
    GuestSkill.objects.create(guest=guest, skill=illegal_skills["zhanlong_dust_ruse"], source=GuestSkill.Source.VIRTUAL)
    GuestSkill.objects.create(
        guest=guest, skill=illegal_skills["zhanlong_bridge_tiger_dragon_roar"], source=GuestSkill.Source.VIRTUAL
    )
    GuestSkill.objects.create(
        guest=guest, skill=illegal_skills["future_event_unbooked_boss_skill"], source=GuestSkill.Source.VIRTUAL
    )

    benchmark = LadderRealBenchmark(
        sample_count=5,
        p50_guest_count=10,
        p90_guest_count=12,
        p50_avg_level=50,
        p90_avg_level=60,
        p98_avg_level=70,
        p50_high_rarity_ratio=0.3,
        p90_high_rarity_ratio=0.5,
        p50_guest_power=3000,
        p90_guest_power=5000,
        p98_guest_power=7000,
        p50_xisuidan=0.0,
        p90_xisuidan=0.0,
        p50_gear_count=4.0,
        p90_gear_count=6.0,
    )
    _grow_single_dedicated_rival(
        manor_id=manor.id,
        quantile=0.70,
        benchmark=benchmark,
        templates_by_rarity=_eligible_guest_templates_by_rarity(),
        gears_by_slot=_eligible_gear_templates_by_slot(),
        skill_pool=_eligible_skills(),
        catchup_ratio=0.3,
        rng=random.Random(7),
    )

    learned_keys = set(GuestSkill.objects.filter(guest=guest).values_list("skill__key", flat=True))
    for sk_key in illegal_skills:
        assert sk_key not in learned_keys
    assert valid_skill.key in learned_keys

    # 普通复用 Bot 若存在残留 BOSS 技能，同步排位快照时也会自动清理
    GuestSkill.objects.create(
        guest=guest, skill=illegal_skills["kunlun_xuanyuan_sword"], source=GuestSkill.Source.VIRTUAL
    )
    sync_virtual_participant_lineup(manor, tier_key="youxia", archetype="balanced")
    assert not GuestSkill.objects.filter(guest=guest, skill=illegal_skills["kunlun_xuanyuan_sword"]).exists()


@pytest.mark.django_db
def test_ladder_promotion_shield_preserved_across_non_settlement_sync_and_0_score_cache_invalidated(
    django_user_model, django_capture_on_commit_callbacks
):
    from django.db import transaction

    from gameplay.models import ResourceEvent
    from gameplay.selectors.arena.ladder import build_ladder_page_context, get_manor_ladder_official_title
    from gameplay.services.arena.ladder_core import (
        buy_extra_ladder_challenge,
        get_or_create_active_ladder_season,
        get_or_create_participant_locked,
        invalidate_manor_ladder_tier_cache,
        sync_participant_tier_locked,
    )
    from gameplay.services.arena.ladder_rules import load_arena_ladder_rules

    rules = load_arena_ladder_rules()
    now = timezone.now()
    u = django_user_model.objects.create_user(username="ladder_shield_user", password="password123")
    manor = get_manor(u)
    manor.prestige = 2000
    manor.arena_coins = 100
    manor.save(update_fields=["prestige", "arena_coins"])

    # 1. 晋级护盾在 allow_shield=False 预检同步（如刷新/开战阶段 1）时绝不被剥夺或提前降段
    season = get_or_create_active_ladder_season(now=now)
    with transaction.atomic():
        p = get_or_create_participant_locked(season, manor, now=now, rules=rules)
        p.score = 600
        p.save(update_fields=["score"])
        sync_participant_tier_locked(season, p, allow_shield=True, rules=rules)
    p.refresh_from_db()
    assert p.tier_key == "xiaowei"
    assert p.promotion_shield_remaining == 2

    # 跌破 600 分：先模拟非结算只读/预检同步 allow_shield=False，护盾应保持 2 层且段位不变
    p.score = 580
    p.save(update_fields=["score"])
    with transaction.atomic():
        sync_participant_tier_locked(season, p, allow_shield=False, rules=rules)
    p.refresh_from_db()
    assert p.tier_key == "xiaowei"
    assert p.promotion_shield_remaining == 2

    # 连续两次对战结算（allow_shield=True）耗尽 2 层护盾，第 3 次才降段
    for expected_shield in (1, 0):
        with transaction.atomic():
            sync_participant_tier_locked(season, p, allow_shield=True, rules=rules)
        p.refresh_from_db()
        assert p.tier_key == "xiaowei"
        assert p.promotion_shield_remaining == expected_shield
    with transaction.atomic():
        sync_participant_tier_locked(season, p, allow_shield=True, rules=rules)
    p.refresh_from_db()
    assert p.tier_key == "youxia"

    # 2. 补买挑战次数记录负向角斗币 ResourceEvent 流水
    buy_res = buy_extra_ladder_challenge(manor, now=now)
    assert buy_res["cost_coins"] == 20
    assert ResourceEvent.objects.filter(manor=manor, note="群雄逐鹿补买挑战次数").exists()

    # 3. 统一 20/10 编制下，跨段展示与实战不再截断对手已配置的 4+4=8 人双队阵容
    opp_u = django_user_model.objects.create_user(username="ladder_big_opp", password="password123")
    opp_manor = get_manor(opp_u)
    opp_manor.prestige = 3000
    opp_manor.save(update_fields=["prestige"])
    opp_guests = [_make_guest(opp_manor, key=f"big_opp_g{i}", level=30) for i in range(8)]
    save_ladder_lineup(
        opp_manor,
        side="defense",
        team1_guest_ids=[g.id for g in opp_guests[:4]],
        team2_guest_ids=[g.id for g in opp_guests[4:8]],
        skip_prestige_check=True,
    )
    with transaction.atomic():
        opp_p = get_or_create_participant_locked(season, opp_manor, now=now, rules=rules)
        opp_p.score = 1300
        opp_p.tier_key = "xiaowei"
        opp_p.save(update_fields=["score", "tier_key"])
    p.score = 0
    p.candidate_manor_ids = [opp_manor.id]
    p.save(update_fields=["score", "candidate_manor_ids"])

    ctx = build_ladder_page_context(manor, now=now)
    assert ctx["my_official_title"] == "平民"
    assert len(ctx["candidates"]) == 1
    cand = ctx["candidates"][0]
    assert cand["match_guest_cap"] == 20
    assert cand["match_team_cap"] == 14
    assert len(cand["defense_team1"]) == 4
    assert len(cand["defense_team2"]) == 4
    assert cand["defense_valid_count"] == 8

    with django_capture_on_commit_callbacks(execute=True):
        invalidate_manor_ladder_tier_cache(manor.pk)
    assert get_manor_ladder_official_title(manor)["label"] == "平民"


@pytest.mark.django_db
def test_ladder_dedicated_bot_hidden_from_map_manor_detail_api(client, django_user_model):
    viewer = django_user_model.objects.create_user(username="map_viewer_ladder", password="password123")
    get_manor(viewer)
    client.force_login(viewer)

    ded_user = django_user_model.objects.create_user(username="map_hidden_ded", password="password123")
    ded_manor = get_manor(ded_user)
    now = timezone.now()
    BotProfile.objects.create(
        manor=ded_manor,
        archetype=BotProfile.Archetype.BALANCED,
        state=BotProfile.State.ACTIVE,
        prestige_band="middle",
        target_prestige_band="middle",
        current_prestige_band="middle",
        is_ladder_dedicated=True,
        growth_seed=91,
        next_growth_at=now + timedelta(hours=1),
        abandon_at=now + timedelta(days=30),
        retire_at=now + timedelta(days=60),
    )

    resp = client.get(reverse("gameplay:manor_detail_api", kwargs={"manor_id": ded_manor.id}))
    assert resp.status_code == 404


@pytest.mark.django_db
def test_ladder_bout_timeout_resolves_fairly_by_remaining_hp_not_defender_bias(monkeypatch, django_user_model):
    from types import SimpleNamespace

    from gameplay.services.arena import ladder_core
    from gameplay.services.arena.ladder_rules import load_arena_ladder_rules
    from gameplay.services.arena.snapshots import build_entry_guest_snapshot

    u1 = django_user_model.objects.create_user(username="timeout_atk", password="password123")
    u2 = django_user_model.objects.create_user(username="timeout_def", password="password123")
    m1 = get_manor(u1)
    m2 = get_manor(u2)
    g1 = _make_guest(m1, key="to_atk_g1", level=30)
    g2 = _make_guest(m2, key="to_def_g1", level=30)

    s1 = build_entry_guest_snapshot(g1)
    s2 = build_entry_guest_snapshot(g2)
    s1["guest_id"] = g1.id
    s2["guest_id"] = g2.id

    # 模拟 48 回合超时：底层引擎默认把 winner 标为 defender，但攻方血量 95% 远高于守方 5%
    fake_report = SimpleNamespace(
        winner="defender",
        attacker_team=[{"combatant_slot": 0, "remaining_hp": 950, "max_hp": 1000, "damage_dealt": 950}],
        defender_team=[{"combatant_slot": 0, "remaining_hp": 50, "max_hp": 1000, "damage_dealt": 50}],
        rounds=[{"round": i} for i in range(1, 49)],
    )
    monkeypatch.setattr(ladder_core, "simulate_report", lambda **kwargs: fake_report)

    outcome = ladder_core._simulate_single_bout(
        bout_number=1,
        label="第一局",
        attacker_team_no=1,
        defender_team_no=1,
        attacker_manor=m1,
        defender_manor=m2,
        attacker_snaps=[s1],
        defender_snaps=[s2],
        attacker_fatigued=False,
        defender_fatigued=False,
        seed=42,
        rules=load_arena_ladder_rules(),
    )
    assert outcome.winner_side == "attacker"
    assert outcome.report.winner == "attacker"


@pytest.mark.django_db
def test_youxia_newbie_protection_stratified_pool_and_friendly_power_candidates(django_user_model):
    import random

    from django.db import transaction

    from gameplay.services.arena.ladder_core import (
        draw_ladder_candidates,
        get_or_create_active_ladder_season,
        get_or_create_participant_locked,
    )
    from gameplay.services.arena.ladder_rules import load_arena_ladder_rules
    from gameplay.services.virtual_player_core.selectors import list_active_ordinary_bot_manors_for_ladder

    now = timezone.now()
    # 1. 验证普通复用虚拟池按真实 V2 三档声望分层配额抽取（含 junior 与 senior），不会全抽满级 mythic 大佬
    created_bands = [
        ("newbie", 400),
        ("junior", 1200),
        ("middle", 3000),
        ("senior", 12000),
        ("veteran", 40000),
        ("elite", 80000),
        ("legend", 150000),
        ("mythic", 300000),
    ]
    for idx, (band, prest) in enumerate(created_bands):
        u = django_user_model.objects.create_user(username=f"strat_bot_{idx}", password="password123")
        m = get_manor(u)
        m.prestige = prest
        m.save(update_fields=["prestige"])
        BotProfile.objects.create(
            manor=m,
            archetype=BotProfile.Archetype.BALANCED,
            state=BotProfile.State.ACTIVE,
            prestige_band=band,
            target_prestige_band=band,
            current_prestige_band=band,
            growth_seed=200 + idx,
            next_growth_at=now + timedelta(hours=1),
            abandon_at=now + timedelta(days=30),
            retire_at=now + timedelta(days=60),
        )
    picked_ordinary = list_active_ordinary_bot_manors_for_ladder(exclude_manor_ids=set(), limit=5)
    picked_bands = {BotProfile.objects.get(manor=m).current_prestige_band for m, _ in picked_ordinary}
    assert picked_bands & {"newbie", "junior"}, "游侠托底必须包含 newbie/junior 低声望普通 Bot"
    assert "junior" in picked_bands, "真实 V2 junior（500~2000）段位普通 Bot 必须命中第一档配额"
    assert picked_bands & {"middle", "senior", "veteran"}, "中坚档必须承接 middle/senior/veteran 普通 Bot"

    # 2. 验证游侠段位萌新在满池大佬混战时，4 名候选里至少 2 名落在可战胜战力带
    rules = load_arena_ladder_rules()
    season = get_or_create_active_ladder_season(now=now)

    newbie_u = django_user_model.objects.create_user(username="yx_newbie_hero", password="password123")
    newbie_m = get_manor(newbie_u)
    newbie_m.prestige = 600
    newbie_m.save(update_fields=["prestige"])
    ng1 = _make_guest(newbie_m, key="yx_nb_g1", level=10, force=50)
    ng2 = _make_guest(newbie_m, key="yx_nb_g2", level=10, force=50)
    save_ladder_lineup(newbie_m, side="attack", team1_guest_ids=[ng1.id], team2_guest_ids=[ng2.id])
    with transaction.atomic():
        newbie_p = get_or_create_participant_locked(season, newbie_m, now=now, rules=rules)

    weak_ids: set[int] = set()
    for i in range(3):
        wu = django_user_model.objects.create_user(username=f"yx_weak_{i}", password="password123")
        wm = get_manor(wu)
        wm.prestige = 600
        wm.save(update_fields=["prestige"])
        wg1 = _make_guest(wm, key=f"yx_w_{i}_1", level=8, force=40)
        wg2 = _make_guest(wm, key=f"yx_w_{i}_2", level=8, force=40)
        save_ladder_lineup(wm, side="defense", team1_guest_ids=[wg1.id], team2_guest_ids=[wg2.id])
        with transaction.atomic():
            wp = get_or_create_participant_locked(season, wm, now=now, is_virtual=True, rules=rules)
            wp.score = 10 + i
            wp.save(update_fields=["score"])
        weak_ids.add(wm.id)

    for i in range(6):
        su = django_user_model.objects.create_user(username=f"yx_whale_{i}", password="password123")
        sm = get_manor(su)
        sm.prestige = 50000
        sm.save(update_fields=["prestige"])
        sg1 = _make_guest(sm, key=f"yx_s_{i}_1", level=95, force=900)
        sg2 = _make_guest(sm, key=f"yx_s_{i}_2", level=95, force=900)
        save_ladder_lineup(sm, side="defense", team1_guest_ids=[sg1.id], team2_guest_ids=[sg2.id])
        with transaction.atomic():
            sp = get_or_create_participant_locked(season, sm, now=now, is_virtual=True, rules=rules)
            sp.score = 50 + i
            sp.save(update_fields=["score"])

    cands = draw_ladder_candidates(season, newbie_p, now=now, rules=rules, rng=random.Random(7))
    assert len(cands) == 4
    friendly_hits = sum(1 for cid in cands if cid in weak_ids)
    assert friendly_hits >= 2, f"游侠萌新 4 名候选应至少包含 2 名可战胜低战对手，实际仅 {friendly_hits} 名"


@pytest.mark.django_db
def test_ladder_dedicated_rivals_track_early_real_guest_counts_without_inflation(django_user_model):
    from gameplay.services.arena.ladder_core import get_or_create_active_ladder_season
    from gameplay.services.arena.ladder_virtual import _compute_target_for_quantile, sample_real_ladder_benchmarks

    now = timezone.now()
    season = get_or_create_active_ladder_season(now=now)
    # 模拟游戏初期：全服活跃真人玩家普遍只有 4~5 名门客
    for idx, guest_num in enumerate((4, 5, 5)):
        u = django_user_model.objects.create_user(username=f"early_real_{idx}", password="password123")
        u.last_login = now
        u.save(update_fields=["last_login"])
        m = get_manor(u)
        m.prestige = 800
        m.save(update_fields=["prestige"])
        for g_idx in range(guest_num):
            _make_guest(m, key=f"er_{idx}_{g_idx}", level=12, force=80)

    benchmark = sample_real_ladder_benchmarks(season, now=now)
    assert benchmark.sample_count >= 3
    assert benchmark.p50_guest_count <= 5
    assert benchmark.p90_guest_count <= 5

    # 即使最高分位排位专属宿敌，初期门客数也严格跟随真人规模，绝不会暴涨到 10+ 名碾压真人
    for norm_q in (0.0, 0.5, 1.0):
        target_guests, *_ = _compute_target_for_quantile(norm_q, benchmark)
        assert 2 <= target_guests <= benchmark.p90_guest_count + 2
        assert target_guests <= 7


@pytest.mark.django_db
def test_ladder_permanent_youxia_rookies_calibrated_and_isolated_from_auto_training(django_user_model):
    import random

    from gameplay.services.arena.ladder_core import get_or_create_active_ladder_season
    from gameplay.services.arena.ladder_rules import load_arena_ladder_rules
    from gameplay.services.arena.ladder_virtual import (
        _ROOKIE_SCORE_SOFT_CEILING,
        LadderRealBenchmark,
        _create_dedicated_ladder_rivals,
        _eligible_gear_templates_by_slot,
        _eligible_guest_templates_by_rarity,
        _eligible_skills,
        _grow_single_dedicated_rival,
        simulate_virtual_ladder_circulation,
        sync_virtual_participant_lineup,
    )
    from gameplay.services.virtual_player_core.selectors import (
        count_dedicated_ladder_bot_profiles_by_tier,
        list_dedicated_ladder_bot_manors,
    )
    from guests.models import GuestRarity, GuestTemplate
    from guests.services.training import ensure_auto_training

    now = timezone.now()
    rules = load_arena_ladder_rules()
    season = get_or_create_active_ladder_season(now=now)

    # 准备黑/灰/绿/蓝/紫门客模板（基础血量贴合正式品质档位）
    for rarity, prefix, base_hp in (
        (GuestRarity.BLACK, "rk_black", 100),
        (GuestRarity.GRAY, "rk_gray", 250),
        (GuestRarity.GREEN, "rk_green", 400),
        (GuestRarity.BLUE, "rk_blue", 600),
        (GuestRarity.PURPLE, "rk_purple", 800),
    ):
        for idx in range(6):
            GuestTemplate.objects.get_or_create(
                key=f"{prefix}_{idx}",
                defaults={
                    "name": f"{prefix}_{idx}",
                    "rarity": rarity,
                    "archetype": GuestArchetype.MILITARY,
                    "base_attack": 28,
                    "base_intellect": 12,
                    "base_defense": 22,
                    "base_agility": 20,
                    "base_luck": 10,
                    "base_hp": base_hp,
                    "recruitable": True,
                    "is_world_unique": False,
                },
            )

    # 模拟极度内卷的老服基准：全服活跃真人已是 20 名 95 级大佬
    mature_benchmark = LadderRealBenchmark(
        sample_count=50,
        p50_guest_count=18,
        p90_guest_count=20,
        p50_avg_level=85,
        p90_avg_level=95,
        p98_avg_level=100,
        p50_high_rarity_ratio=0.70,
        p90_high_rarity_ratio=0.95,
        p50_guest_power=4500,
        p90_guest_power=6500,
        p98_guest_power=8000,
        p50_xisuidan=5.0,
        p90_xisuidan=9.0,
        p50_gear_count=9.0,
        p90_gear_count=11.0,
    )

    rng = random.Random(2026)
    created = _create_dedicated_ladder_rivals(
        needed_count=4,
        existing_dedicated_count=0,
        now=now,
        rng=rng,
        is_rookie=True,
    )
    assert created == 4
    rookie_cnt, high_cnt = count_dedicated_ladder_bot_profiles_by_tier()
    assert rookie_cnt == 4
    assert high_cnt == 0

    templates_by_rarity = _eligible_guest_templates_by_rarity()
    gears_by_slot = _eligible_gear_templates_by_slot()
    skill_pool = _eligible_skills()

    # 将第 1 个常驻新秀设为初入茅庐（quantile=0.08），验证其门客数 3~4 名、黑/灰为主、3~8 级、带自然人名且绝不触发自动修炼
    dedicated_rows = list_dedicated_ladder_bot_manors(limit=10)
    first_manor, first_arch, _ = dedicated_rows[0]
    BotProfile.objects.filter(manor=first_manor).update(ladder_target_quantile=0.08)

    _grow_single_dedicated_rival(
        manor_id=first_manor.id,
        quantile=0.08,
        benchmark=mature_benchmark,
        templates_by_rarity=templates_by_rarity,
        gears_by_slot=gears_by_slot,
        skill_pool=skill_pool,
        catchup_ratio=0.30,
        rng=random.Random(101),
    )
    first_guests = list(Guest.objects.filter(manor=first_manor))
    assert 3 <= len(first_guests) <= 4
    assert all(g.rarity in {GuestRarity.BLACK, GuestRarity.GRAY} for g in first_guests)
    assert all(3 <= int(g.level) <= 8 for g in first_guests)
    assert all(bool((g.custom_name or "").strip()) for g in first_guests)
    # 排位专属新秀严禁被全局自动修炼推向 100 级
    assert ensure_auto_training(first_guests[0], now=now) is False
    first_guests[0].refresh_from_db()
    assert first_guests[0].training_complete_at is None

    # 同步所有 4 名新秀上阵，并验证虚拟对局模拟后积分按分位被软封顶在游侠段（最低档 <= 300，全局 <= 900）
    for m, arch, q in dedicated_rows:
        p, _ = ArenaLadderParticipant.objects.get_or_create(
            season=season,
            manor=m,
            defaults={"score": _ROOKIE_SCORE_SOFT_CEILING, "tier_key": "youxia", "is_virtual": True},
        )
        p.score = _ROOKIE_SCORE_SOFT_CEILING
        p.save(update_fields=["score"])
        sync_virtual_participant_lineup(m, tier_key="youxia", archetype=arch, rules=rules, mutate_live_guests=True)

    simulate_virtual_ladder_circulation(season, rules=rules, now=now, pairs=20, rng=random.Random(99))
    for m, _arch, _q in dedicated_rows:
        p = ArenaLadderParticipant.objects.get(season=season, manor=m)
        assert int(p.score) <= _ROOKIE_SCORE_SOFT_CEILING
        assert p.tier_key == "youxia"
    # 初入茅庐档（q=0.08）若参与过对局，积分受分层软顶约束不会飙高
    from gameplay.services.arena.ladder_virtual import _rookie_score_ceiling_for_quantile

    assert _rookie_score_ceiling_for_quantile(0.08, max_ceiling=3100) == 150
    assert _rookie_score_ceiling_for_quantile(0.20, max_ceiling=3100) == 250
    assert _rookie_score_ceiling_for_quantile(0.30, max_ceiling=3100) == 350
    assert _rookie_score_ceiling_for_quantile(0.38, max_ceiling=3100) == 450
    assert _rookie_score_ceiling_for_quantile(0.46, max_ceiling=3100) == _ROOKIE_SCORE_SOFT_CEILING

    # 验证即使历史高段位宿敌主键更小且数量超限，按分位拉取仍能完整返回全部常驻新秀
    _create_dedicated_ladder_rivals(
        needed_count=3,
        existing_dedicated_count=0,
        now=now,
        rng=random.Random(2027),
        is_rookie=False,
    )
    split_rows = list_dedicated_ladder_bot_manors(limit=5, rookie_limit=4, high_limit=2)
    rookie_selected = [q for _m, _a, q in split_rows if q < 0.50]
    high_selected = [q for _m, _a, q in split_rows if q >= 0.50]
    assert len(rookie_selected) == 4
    assert len(high_selected) == 2


@pytest.mark.django_db
def test_settle_expired_ladder_seasons_resumes_mid_phase_b_without_resettling(django_user_model):
    _seed_reward_items()
    now = timezone.now()
    season1 = ArenaLadderSeason.objects.create(
        season_number=1,
        season_key="S1",
        starts_at=now - timedelta(days=45),
        ends_at=now - timedelta(minutes=5),
        status=ArenaLadderSeason.Status.SETTLED,
        settled_at=now - timedelta(minutes=4),
    )
    ArenaLadderSeason.objects.create(
        season_number=2,
        season_key="S2",
        starts_at=now - timedelta(minutes=4),
        ends_at=now + timedelta(days=45),
        status=ArenaLadderSeason.Status.ACTIVE,
    )

    u_paid = django_user_model.objects.create_user(username="ladder_resume_paid", password="password123")
    u_unpaid = django_user_model.objects.create_user(username="ladder_resume_unpaid", password="password123")
    u_zero = django_user_model.objects.create_user(username="ladder_resume_zero", password="password123")
    m_paid, m_unpaid, m_zero = get_manor(u_paid), get_manor(u_unpaid), get_manor(u_zero)

    ArenaLadderParticipant.objects.create(
        season=season1,
        manor=m_paid,
        score=2300,
        peak_score=2300,
        tier_key="fangbo",
        peak_tier_key="fangbo",
        matches_played=5,
        final_rank=1,
        season_reward_settled=True,
    )
    p_unpaid = ArenaLadderParticipant.objects.create(
        season=season1,
        manor=m_unpaid,
        score=1700,
        peak_score=1700,
        tier_key="zhuhou",
        peak_tier_key="zhuhou",
        matches_played=4,
        final_rank=2,
        season_reward_settled=False,
    )
    p_zero = ArenaLadderParticipant.objects.create(
        season=season1,
        manor=m_zero,
        score=0,
        peak_score=0,
        tier_key="youxia",
        peak_tier_key="youxia",
        matches_played=0,
        final_rank=3,
        season_reward_settled=False,
    )

    res = settle_expired_ladder_seasons(now=now)
    assert res == {"settled_seasons": 0, "rewarded_players": 1}
    assert ArenaLadderSeason.objects.count() == 2

    m_paid.refresh_from_db()
    m_unpaid.refresh_from_db()
    m_zero.refresh_from_db()
    p_unpaid.refresh_from_db()
    p_zero.refresh_from_db()
    assert m_paid.arena_coins == 0
    assert m_unpaid.arena_coins > 0
    assert m_zero.arena_coins == 0
    assert p_unpaid.season_reward_settled is True
    assert p_zero.season_reward_settled is True
    assert Message.objects.filter(manor=m_unpaid, kind=Message.Kind.REWARD).count() == 1
    assert Message.objects.filter(manor=m_paid, kind=Message.Kind.REWARD).count() == 0
    assert Message.objects.filter(manor=m_zero, kind=Message.Kind.REWARD).count() == 0

    # 再次执行完全幂等
    assert settle_expired_ladder_seasons(now=now) == {"settled_seasons": 0, "rewarded_players": 0}


@pytest.mark.django_db
def test_challenge_action_token_cross_manor_rejected_and_phase3_conflict_idempotent(django_user_model, monkeypatch):
    from django.db import IntegrityError

    from gameplay.services.arena import ladder_core

    u_a = django_user_model.objects.create_user(username="ladder_tok_a", password="password123")
    u_b = django_user_model.objects.create_user(username="ladder_tok_b", password="password123")
    u_def = django_user_model.objects.create_user(username="ladder_tok_def", password="password123")
    m_a, m_b, m_def = get_manor(u_a), get_manor(u_b), get_manor(u_def)
    for m in (m_a, m_b, m_def):
        m.prestige = 2000
        m.action_points = 500
        m.save(update_fields=["prestige", "action_points"])

    for idx, m in enumerate((m_a, m_b, m_def)):
        g1 = _make_guest(m, key=f"tok_g_{idx}_1", level=30, force=200)
        g2 = _make_guest(m, key=f"tok_g_{idx}_2", level=30, force=200)
        save_ladder_lineup(m, side="attack", team1_guest_ids=[g1.id], team2_guest_ids=[g2.id])
        save_ladder_lineup(m, side="defense", team1_guest_ids=[g1.id], team2_guest_ids=[g2.id])

    p_a = ensure_participant_and_candidates(m_a)
    p_b = ensure_participant_and_candidates(m_b)
    ensure_participant_and_candidates(m_def)
    season = get_or_create_active_ladder_season()
    for p in (p_a, p_b):
        p.candidate_manor_ids = [m_def.id]
        p.save(update_fields=["candidate_manor_ids"])

    # 1. 阶段 2 期间另一庄园抢先写入同一 action_token -> 阶段 3 拒绝跨庄园凭证且不扣行动力
    shared_token = uuid4()
    orig_sim = ladder_core.simulate_ladder_wheel_battle

    def _sim_insert_other_manor(**kwargs):
        ArenaLadderMatch.objects.create(
            season=season,
            attacker_manor=m_b,
            defender_manor=m_def,
            action_token=shared_token,
            attacker_won=True,
        )
        return orig_sim(**kwargs)

    monkeypatch.setattr(ladder_core, "simulate_ladder_wheel_battle", _sim_insert_other_manor)
    with pytest.raises(ArenaLadderError, match="本次请求已失效或重复提交，请刷新页面后重试"):
        challenge_ladder_opponent(m_a, target_manor_id=m_def.id, action_token=shared_token)
    m_a.refresh_from_db()
    assert m_a.action_points == 500

    # 2. 阶段 2 期间同一庄园抢先完成（且刷新清空了候选列表）-> 阶段 3 幂等返回既有结果且不重复扣费
    retry_token = uuid4()
    created_in_race: dict[str, int] = {}

    def _sim_insert_same_manor(**kwargs):
        row = ArenaLadderMatch.objects.create(
            season=season,
            attacker_manor=m_a,
            defender_manor=m_def,
            action_token=retry_token,
            attacker_won=True,
            attacker_score_before=0,
            attacker_score_after=20,
            attacker_score_delta=20,
        )
        created_in_race["id"] = row.pk
        ArenaLadderParticipant.objects.filter(pk=p_a.pk).update(candidate_manor_ids=[])
        return orig_sim(**kwargs)

    monkeypatch.setattr(ladder_core, "simulate_ladder_wheel_battle", _sim_insert_same_manor)
    replay_payload = challenge_ladder_opponent(m_a, target_manor_id=m_def.id, action_token=retry_token)
    assert replay_payload["match_id"] == created_in_race["id"]
    m_a.refresh_from_db()
    assert m_a.action_points == 500

    # 3. 阶段 3 create 抛出 IntegrityError（同庄园并发插入）-> 回滚阶段 3 扣费与改分并返回幂等结果
    ArenaLadderMatch.objects.filter(pk=created_in_race["id"]).delete()
    ArenaLadderParticipant.objects.filter(pk=p_a.pk).update(candidate_manor_ids=[m_def.id])
    monkeypatch.setattr(ladder_core, "simulate_ladder_wheel_battle", orig_sim)
    conflict_token = uuid4()
    preexisting = ArenaLadderMatch.objects.create(
        season=season,
        attacker_manor=m_a,
        defender_manor=m_def,
        action_token=conflict_token,
        attacker_won=True,
        attacker_score_before=0,
        attacker_score_after=18,
        attacker_score_delta=18,
    )
    orig_lookup = ladder_core._lookup_existing_match_for_action_token
    lookup_calls = {"count": 0}

    def _lookup_miss_until_conflict(token, *, attacker_manor_id, for_update=False):
        lookup_calls["count"] += 1
        if lookup_calls["count"] <= 3:
            return None
        return orig_lookup(token, attacker_manor_id=attacker_manor_id, for_update=for_update)

    monkeypatch.setattr(ladder_core, "_lookup_existing_match_for_action_token", _lookup_miss_until_conflict)
    monkeypatch.setattr(
        ArenaLadderMatch.objects,
        "create",
        lambda **_kwargs: (_ for _ in ()).throw(IntegrityError("duplicate action_token")),
    )
    conflict_res = challenge_ladder_opponent(m_a, target_manor_id=m_def.id, action_token=conflict_token)
    assert conflict_res["match_id"] == preexisting.pk
    m_a.refresh_from_db()
    p_a.refresh_from_db()
    assert m_a.action_points == 500
    assert p_a.score == 0
    assert p_a.matches_played == 0

    # 4. 阶段 3 create 抛出跨庄园 action_token 冲突 -> 回滚阶段 3 并抛出 ArenaLadderError
    lookup_calls["count"] = 0
    with pytest.raises(ArenaLadderError, match="本次请求已失效或重复提交，请刷新页面后重试"):
        challenge_ladder_opponent(m_a, target_manor_id=m_def.id, action_token=shared_token)
    m_a.refresh_from_db()
    p_a.refresh_from_db()
    assert m_a.action_points == 500
    assert p_a.score == 0
    assert p_a.matches_played == 0


@pytest.mark.django_db
def test_daily_settlement_filters_wins_by_season_and_continues_on_integrity_error(django_user_model, monkeypatch):
    from django.db import IntegrityError

    from gameplay.services.arena import ladder_settlement

    _seed_reward_items()
    now = timezone.now()
    yesterday = timezone.localdate(now) - timedelta(days=1)
    yesterday_dt = timezone.make_aware(
        timezone.datetime.combine(yesterday, timezone.datetime.min.time()) + timedelta(hours=10),
        timezone.get_current_timezone(),
    )

    s1 = ArenaLadderSeason.objects.create(
        season_number=1,
        season_key="S1",
        starts_at=yesterday_dt - timedelta(days=45),
        ends_at=yesterday_dt + timedelta(hours=1),
        status=ArenaLadderSeason.Status.SETTLED,
        settled_at=yesterday_dt + timedelta(hours=1),
    )
    s2 = ArenaLadderSeason.objects.create(
        season_number=2,
        season_key="S2",
        starts_at=yesterday_dt + timedelta(hours=1),
        ends_at=now + timedelta(days=45),
        status=ArenaLadderSeason.Status.ACTIVE,
    )

    u_split = django_user_model.objects.create_user(username="ladder_daily_split", password="password123")
    u_first = django_user_model.objects.create_user(username="ladder_daily_first", password="password123")
    u_second = django_user_model.objects.create_user(username="ladder_daily_second", password="password123")
    u_opp = django_user_model.objects.create_user(username="ladder_daily_opp2", password="password123")
    m_split, m_first, m_second, m_opp = get_manor(u_split), get_manor(u_first), get_manor(u_second), get_manor(u_opp)
    for m in (m_split, m_first, m_second, m_opp):
        m.prestige = 3000
        m.save(update_fields=["prestige"])

    for m in (m_split, m_first, m_second):
        ArenaLadderParticipant.objects.create(season=s2, manor=m, score=2200, peak_score=2200, tier_key="fangbo")

    # u_split 跨赛季合计 4 胜（S1 2 胜 + S2 2 胜），按归属赛季 S2 不满足 3 胜门槛
    for season_obj, offset_minutes in ((s1, 0), (s1, 5), (s2, 120), (s2, 125)):
        row = ArenaLadderMatch.objects.create(
            season=season_obj, attacker_manor=m_split, defender_manor=m_opp, attacker_won=True
        )
        ArenaLadderMatch.objects.filter(pk=row.pk).update(created_at=yesterday_dt + timedelta(minutes=offset_minutes))

    # u_first 与 u_second 均在 S2 拿到 3 胜
    for m in (m_first, m_second):
        for step in range(3):
            row = ArenaLadderMatch.objects.create(season=s2, attacker_manor=m, defender_manor=m_opp, attacker_won=True)
            ArenaLadderMatch.objects.filter(pk=row.pk).update(created_at=yesterday_dt + timedelta(minutes=180 + step))

    # 模拟第一个玩家并发写入日志触发 IntegrityError：跳过不发币、不中断后续玩家发奖
    orig_create = ArenaLadderDailyRewardLog.objects.create

    def _flaky_create(*args, **kwargs):
        if kwargs.get("manor").pk == m_first.pk:
            raise IntegrityError("concurrent duplicate daily reward log")
        return orig_create(*args, **kwargs)

    monkeypatch.setattr(ArenaLadderDailyRewardLog.objects, "create", _flaky_create)
    res = settle_arena_ladder_daily(target_date=yesterday, now=now)
    assert res["skipped"] is False
    assert res["rewarded"] == 1

    m_split.refresh_from_db()
    m_first.refresh_from_db()
    m_second.refresh_from_db()
    assert m_split.arena_coins == 0
    assert m_first.arena_coins == 0
    assert m_second.arena_coins == 30
    assert Message.objects.filter(manor=m_first, kind=Message.Kind.REWARD).count() == 0
    assert Message.objects.filter(manor=m_second, kind=Message.Kind.REWARD).count() == 1

    # 锁争用时安全跳过
    monkeypatch.setattr(ladder_settlement, "acquire_best_effort_lock", lambda *_a, **_kw: (False, True, None))
    other_day = yesterday - timedelta(days=1)
    assert settle_arena_ladder_daily(target_date=other_day, now=now) == {
        "settlement_date": other_day.isoformat(),
        "rewarded": 0,
        "skipped": True,
    }


@pytest.mark.django_db
def test_virtual_circulation_wending_cap_no_score_drop_and_preserves_wending_tier(django_user_model):
    import copy
    import random

    from gameplay.services.arena.ladder_virtual import simulate_virtual_ladder_circulation

    now = timezone.now()
    rules = copy.deepcopy(load_arena_ladder_rules())
    rules["virtual_players"]["wending_virtual_cap"] = 1
    season = get_or_create_active_ladder_season(now=now)

    u_king = django_user_model.objects.create_user(username="ladder_vp_king", password="password123")
    u_contender = django_user_model.objects.create_user(username="ladder_vp_contender", password="password123")
    m_king, m_contender = get_manor(u_king), get_manor(u_contender)

    for idx, (m, score, tier_key) in enumerate(((m_king, 2600, "wending"), (m_contender, 2495, "fangbo"))):
        BotProfile.objects.create(
            manor=m,
            archetype=BotProfile.Archetype.BALANCED,
            state=BotProfile.State.ACTIVE,
            prestige_band="mythic",
            target_prestige_band="mythic",
            current_prestige_band="mythic",
            is_ladder_dedicated=True,
            ladder_target_quantile=0.95,
            growth_seed=500 + idx,
            next_growth_at=now + timedelta(hours=1),
            abandon_at=now + timedelta(days=30),
            retire_at=now + timedelta(days=60),
        )
        ArenaLadderParticipant.objects.create(
            season=season,
            manor=m,
            score=score,
            peak_score=score,
            tier_key=tier_key,
            peak_tier_key=tier_key,
            is_virtual=True,
        )

    class _ContenderAlwaysWinsRng(random.Random):
        def randrange(self, start, stop=None, step=1):
            return 0

        def randint(self, a, b):
            if (a, b) == (-18, 18):
                return 1
            return 12

        def random(self):
            return 0.999  # idx_a=king 败，idx_b=contender(2495) 胜

    simulate_virtual_ladder_circulation(season, rules=rules, now=now, pairs=1, rng=_ContenderAlwaysWinsRng())
    p_contender = ArenaLadderParticipant.objects.get(season=season, manor=m_contender)
    p_king = ArenaLadderParticipant.objects.get(season=season, manor=m_king)
    # 2495 分获胜触发问鼎名额上限时只封顶在 2499，绝不倒扣至 2480
    assert 2495 <= p_contender.score == 2499
    # 已在问鼎且扣分后仍 >= 2500 的虚拟人保持 wending 段位，不盲目降回 fangbo
    assert p_king.score >= 2500
    assert p_king.tier_key == "wending"

    # 已结算赛季不再修改积分
    season.status = ArenaLadderSeason.Status.SETTLED
    season.save(update_fields=["status"])
    king_score_before = p_king.score
    assert (
        simulate_virtual_ladder_circulation(season, rules=rules, now=now, pairs=1, rng=_ContenderAlwaysWinsRng()) == 0
    )
    p_king.refresh_from_db()
    assert p_king.score == king_score_before


@pytest.mark.django_db
def test_invalidate_ladder_tier_cache_defers_until_commit_and_zero_revenge_bonus(django_capture_on_commit_callbacks):
    import copy

    from django.core.cache import cache
    from django.db import transaction

    from gameplay.services.arena.ladder_core import (
        LADDER_TIER_CACHE_KEY_TEMPLATE,
        compute_ladder_score_deltas,
        invalidate_manor_ladder_tier_cache,
    )

    cache_key = LADDER_TIER_CACHE_KEY_TEMPLATE.format(manor_id=987654)
    cache.set(cache_key, {"label": "平民"}, timeout=60)
    with django_capture_on_commit_callbacks(execute=False) as callbacks:
        try:
            with transaction.atomic():
                invalidate_manor_ladder_tier_cache(987654)
                assert cache.get(cache_key) == {"label": "平民"}
                raise RuntimeError("rollback savepoint")
        except RuntimeError:
            pass
    assert callbacks == []
    assert cache.get(cache_key) == {"label": "平民"}

    with django_capture_on_commit_callbacks(execute=True):
        with transaction.atomic():
            invalidate_manor_ladder_tier_cache(987654)
            assert cache.get(cache_key) == {"label": "平民"}
    assert cache.get(cache_key) is None

    rules = copy.deepcopy(load_arena_ladder_rules())
    rules["entry"]["revenge_bonus_percent"] = 0
    normal_delta, _, _ = compute_ladder_score_deltas(
        attacker_won=True,
        attacker_score=1000,
        defender_score=1000,
        attacker_rank=10,
        defender_rank=10,
        attacker_tier_key="youxia",
        attacker_streak_after=1,
        is_revenge=False,
        defender_daily_loss_so_far=0,
        defender_daily_win_score_so_far=0,
        defender_daily_win_coins_so_far=0,
        rules=rules,
    )
    revenge_delta, _, _ = compute_ladder_score_deltas(
        attacker_won=True,
        attacker_score=1000,
        defender_score=1000,
        attacker_rank=10,
        defender_rank=10,
        attacker_tier_key="youxia",
        attacker_streak_after=1,
        is_revenge=True,
        defender_daily_loss_so_far=0,
        defender_daily_win_score_so_far=0,
        defender_daily_win_coins_so_far=0,
        rules=rules,
    )
    assert revenge_delta == normal_delta


@pytest.mark.django_db
def test_defender_win_awards_score_only_no_coins_and_enforces_anti_farming_rules(django_user_model):
    from gameplay.services.arena.ladder_core import compute_ladder_score_deltas

    rules = load_arena_ladder_rules()
    assert rules["scoring"]["defender_daily_win_score_cap"] == 15
    assert rules["scoring"]["defender_win_coins"] == 0
    assert rules["scoring"]["defender_daily_win_coins_cap"] == 0
    assert rules["scoring"]["defender_win_max_score_gap"] == 400
    assert rules["scoring"]["defender_win_same_attacker_daily_limit"] == 1

    # 1. 同段防守成功：只拿 5 分，0 角斗币
    _atk_d, def_d, def_c = compute_ladder_score_deltas(
        attacker_won=False,
        attacker_score=1500,
        defender_score=1600,
        attacker_rank=20,
        defender_rank=10,
        attacker_tier_key="xiaowei",
        defender_tier_key="zhuhou",
        attacker_streak_after=0,
        is_revenge=False,
        defender_daily_loss_so_far=0,
        defender_daily_win_score_so_far=0,
        defender_daily_win_coins_so_far=0,
        same_attacker_defender_wins_today=0,
        rules=rules,
    )
    assert (def_d, def_c) == (5, 0)

    # 2. 游侠互打仍正常给防守分，但游侠（零掉分保护段）撞非保护高段不给防守分
    _, rookie_peer_d, rookie_peer_c = compute_ladder_score_deltas(
        attacker_won=False,
        attacker_score=200,
        defender_score=300,
        attacker_rank=30,
        defender_rank=25,
        attacker_tier_key="youxia",
        defender_tier_key="youxia",
        attacker_streak_after=0,
        is_revenge=False,
        defender_daily_loss_so_far=0,
        defender_daily_win_score_so_far=0,
        defender_daily_win_coins_so_far=0,
        rules=rules,
    )
    assert (rookie_peer_d, rookie_peer_c) == (5, 0)

    _, cross_tier_d, cross_tier_c = compute_ladder_score_deltas(
        attacker_won=False,
        attacker_score=1100,
        defender_score=1250,
        attacker_rank=40,
        defender_rank=20,
        attacker_tier_key="youxia",
        defender_tier_key="xiaowei",
        attacker_streak_after=0,
        is_revenge=False,
        defender_daily_loss_so_far=0,
        defender_daily_win_score_so_far=0,
        defender_daily_win_coins_so_far=0,
        rules=rules,
    )
    assert (cross_tier_d, cross_tier_c) == (0, 0)

    # 3. 跨分差 >= 400 或同对手当日已贡献过防守加分 -> 0 分
    _, wide_gap_d, _ = compute_ladder_score_deltas(
        attacker_won=False,
        attacker_score=1300,
        defender_score=1700,
        attacker_rank=40,
        defender_rank=10,
        attacker_tier_key="xiaowei",
        defender_tier_key="zhuhou",
        attacker_streak_after=0,
        is_revenge=False,
        defender_daily_loss_so_far=0,
        defender_daily_win_score_so_far=0,
        defender_daily_win_coins_so_far=0,
        rules=rules,
    )
    assert wide_gap_d == 0

    _, dup_atk_d, _ = compute_ladder_score_deltas(
        attacker_won=False,
        attacker_score=1500,
        defender_score=1600,
        attacker_rank=20,
        defender_rank=10,
        attacker_tier_key="xiaowei",
        defender_tier_key="zhuhou",
        attacker_streak_after=0,
        is_revenge=False,
        defender_daily_loss_so_far=0,
        defender_daily_win_score_so_far=5,
        defender_daily_win_coins_so_far=0,
        same_attacker_defender_wins_today=1,
        rules=rules,
    )
    assert dup_atk_d == 0

    # 4. 端到端 challenge_ladder_opponent：同人第 2 次打输不重复加分、4 个不同对手封顶 15 分、全程 0 币
    now = timezone.now()
    season = get_or_create_active_ladder_season(now=now)

    u_def = django_user_model.objects.create_user(username="ladder_antifarm_def", password="password123")
    m_def = get_manor(u_def)
    m_def.prestige = 5000
    m_def.arena_coins = 0
    m_def.save(update_fields=["prestige", "arena_coins"])
    def_g1 = _make_guest(m_def, key="af_def_g1", level=80, force=900, hp_bonus=15000)
    def_g2 = _make_guest(m_def, key="af_def_g2", level=80, force=900, hp_bonus=15000)
    save_ladder_lineup(
        m_def, side=ArenaLadderLineupSlot.Side.DEFENSE, team1_guest_ids=[def_g1.id], team2_guest_ids=[def_g2.id]
    )
    p_def = ArenaLadderParticipant.objects.create(
        season=season,
        manor=m_def,
        score=1600,
        peak_score=1600,
        tier_key="zhuhou",
        peak_tier_key="zhuhou",
        daily_date=timezone.localdate(now),
    )

    attackers = []
    for idx in range(4):
        u_a = django_user_model.objects.create_user(username=f"ladder_antifarm_atk_{idx}", password="password123")
        m_a = get_manor(u_a)
        m_a.prestige = 3000
        m_a.action_points = 500
        m_a.save(update_fields=["prestige", "action_points"])
        ag1 = _make_guest(m_a, key=f"af_atk_{idx}_1", level=5, force=15, hp_bonus=0)
        ag2 = _make_guest(m_a, key=f"af_atk_{idx}_2", level=5, force=15, hp_bonus=0)
        save_ladder_lineup(
            m_a, side=ArenaLadderLineupSlot.Side.ATTACK, team1_guest_ids=[ag1.id], team2_guest_ids=[ag2.id]
        )
        p_a = ArenaLadderParticipant.objects.create(
            season=season,
            manor=m_a,
            score=1500,
            peak_score=1500,
            tier_key="xiaowei",
            peak_tier_key="xiaowei",
            daily_date=timezone.localdate(now),
            candidate_manor_ids=[m_def.id],
        )
        attackers.append((m_a, p_a))

    # 攻击者 0 连续挑战两次（含常规二次 + 同日复仇失败）均战败：仅第一次 +5，后续均因同对手去重 +0
    res_first = challenge_ladder_opponent(attackers[0][0], target_manor_id=m_def.id, action_token=uuid4(), now=now)
    assert res_first["attacker_won"] is False
    assert res_first["defender_score_delta"] == 5

    attackers[0][1].refresh_from_db()
    attackers[0][1].candidate_manor_ids = [m_def.id]
    attackers[0][1].save(update_fields=["candidate_manor_ids"])
    res_repeat = challenge_ladder_opponent(attackers[0][0], target_manor_id=m_def.id, action_token=uuid4(), now=now)
    assert res_repeat["attacker_won"] is False
    assert res_repeat["defender_score_delta"] == 0

    revenge_source = ArenaLadderMatch.objects.create(
        season=season,
        attacker_manor=m_def,
        defender_manor=attackers[0][0],
        attacker_won=True,
        attacker_score_before=1605,
        attacker_score_after=1620,
        attacker_score_delta=15,
        defender_score_before=1500,
        defender_score_after=1490,
        defender_score_delta=-10,
    )
    res_revenge = challenge_ladder_opponent(
        attackers[0][0], revenge_match_id=revenge_source.id, action_token=uuid4(), now=now
    )
    assert res_revenge["attacker_won"] is False
    assert res_revenge["defender_score_delta"] == 0

    # 攻击者 1、2 各送一次 -> 分别 +5（累计 10、15）；攻击者 3 送一次 -> 触顶 15 分，记 +0
    expected_deltas = [5, 5, 0]
    for (m_a, _p_a), expected_def_delta in zip(attackers[1:], expected_deltas):
        res = challenge_ladder_opponent(m_a, target_manor_id=m_def.id, action_token=uuid4(), now=now)
        assert res["attacker_won"] is False
        assert res["defender_score_delta"] == expected_def_delta

    p_def.refresh_from_db()
    m_def.refresh_from_db()
    assert p_def.score == 1615
    assert p_def.daily_defense_count == 6
    assert p_def.daily_defense_score_gain == 15
    assert p_def.daily_defense_coins == 0
    assert p_def.matches_played == 0
    assert m_def.arena_coins == 0
    assert (
        ArenaLadderMatch.objects.filter(season=season, defender_manor=m_def, defender_coins_gained__gt=0).count() == 0
    )


@pytest.mark.django_db
def test_virtual_circulation_enforces_daily_attack_defense_caps_and_role_semantics(django_user_model):
    import random

    from gameplay.services.arena.ladder_virtual import simulate_virtual_ladder_circulation

    now = timezone.now()
    rules = load_arena_ladder_rules()
    season = get_or_create_active_ladder_season(now=now)

    bot_manors = []
    for idx in range(10):
        u_bot = django_user_model.objects.create_user(username=f"ladder_vp_cap_{idx}", password="password123")
        m_bot = get_manor(u_bot)
        BotProfile.objects.create(
            manor=m_bot,
            archetype=BotProfile.Archetype.BALANCED,
            state=BotProfile.State.ACTIVE,
            prestige_band="senior",
            target_prestige_band="senior",
            current_prestige_band="senior",
            is_ladder_dedicated=True,
            ladder_target_quantile=0.55 + idx * 0.04,
            growth_seed=800 + idx,
            next_growth_at=now + timedelta(hours=1),
            abandon_at=now + timedelta(days=30),
            retire_at=now + timedelta(days=60),
        )
        ArenaLadderParticipant.objects.create(
            season=season,
            manor=m_bot,
            score=1400 + idx * 15,
            peak_score=1400 + idx * 15,
            tier_key="xiaowei",
            peak_tier_key="xiaowei",
            is_virtual=True,
            daily_date=timezone.localdate(now),
        )
        bot_manors.append(m_bot)

    # 同日连续模拟 15 轮（超过每天 12 轮 Beat 调度），验证每日攻/防次数与防守分上限严格生效
    total_simulated = 0
    for round_idx in range(15):
        total_simulated += simulate_virtual_ladder_circulation(
            season,
            rules=rules,
            now=now,
            pairs=250,
            rng=random.Random(3000 + round_idx),
        )
    assert total_simulated > 0

    participants = list(ArenaLadderParticipant.objects.filter(season=season, manor__in=bot_manors))
    assert len(participants) == 10
    for p in participants:
        assert p.daily_challenges_used <= rules["virtual_players"]["daily_attack_limit"] == 6
        assert p.daily_defense_count <= rules["virtual_players"]["daily_defense_limit"] == 6
        assert p.daily_defense_score_gain <= rules["scoring"]["defender_daily_win_score_cap"] == 15
        assert p.daily_defense_score_loss <= rules["scoring"]["defender_daily_loss_cap"] == 40
        assert p.daily_defense_coins == 0
        # 仅进攻角色计入 matches_played / wins / losses，且 daily_wins 与 wins 口径一致
        assert p.matches_played == p.daily_challenges_used
        assert p.wins + p.losses == p.matches_played
        assert p.daily_wins == p.wins

    # 当日全部虚拟玩家攻防额度耗尽后再跑一轮应为 0 场
    for p in participants:
        p.daily_challenges_used = 6
        p.daily_defense_count = 6
        p.save(update_fields=["daily_challenges_used", "daily_defense_count"])
    assert simulate_virtual_ladder_circulation(season, rules=rules, now=now, pairs=250, rng=random.Random(999)) == 0

    # 跨天自动清零日计数并恢复正常流转
    tomorrow = now + timedelta(days=1)
    next_day_sim = simulate_virtual_ladder_circulation(
        season,
        rules=rules,
        now=tomorrow,
        pairs=250,
        rng=random.Random(1000),
    )
    assert next_day_sim > 0
    refreshed = list(ArenaLadderParticipant.objects.filter(season=season, manor__in=bot_manors))
    assert any(p.daily_date == timezone.localdate(tomorrow) and p.daily_challenges_used <= 1 for p in refreshed)

    # 末尾名次在正偏移夹紧时只回退到相邻前一位，绝不回绕去撞榜首（idx=0）
    class _BottomPositiveOffsetRng(random.Random):
        def randrange(self, start, stop=None, step=1):
            return (stop - 1) if stop is not None else 0

        def randint(self, a, b):
            return 5

        def random(self):
            return 0.999

    day_after = now + timedelta(days=2)
    ordered_by_score = list(
        ArenaLadderParticipant.objects.filter(season=season, manor__in=bot_manors).order_by("-score", "id")
    )
    top_bot = ordered_by_score[0]
    second_last_bot = ordered_by_score[-2]
    assert (
        simulate_virtual_ladder_circulation(
            season,
            rules=rules,
            now=day_after,
            pairs=1,
            rng=_BottomPositiveOffsetRng(),
        )
        == 1
    )
    top_bot.refresh_from_db()
    second_last_bot.refresh_from_db()
    assert top_bot.daily_date != timezone.localdate(day_after)
    assert second_last_bot.daily_date == timezone.localdate(day_after)
    assert second_last_bot.daily_defense_count == 1


@pytest.mark.django_db
def test_robust_top_benchmark_resists_single_whale_outlier_and_wending_cap_is_30(django_user_model):
    from gameplay.services.arena.ladder_virtual import _robust_top_percentile, sample_real_ladder_benchmarks

    rules = load_arena_ladder_rules()
    assert rules["virtual_players"]["wending_virtual_cap"] == 30

    # 1. 12 人中小样本：11 名中游真人（35 级）+ 1 名孤立满级超级巨佬（100 级）
    now = timezone.now()
    season = get_or_create_active_ladder_season(now=now)
    for idx in range(11):
        u = django_user_model.objects.create_user(username=f"ladder_mid_real_{idx}", password="password123")
        u.last_login = now
        u.save(update_fields=["last_login"])
        m = get_manor(u)
        m.prestige = 2000
        m.save(update_fields=["prestige"])
        _make_guest(m, key=f"lmr_{idx}_1", level=35, force=180, hp_bonus=500)
        ArenaLadderParticipant.objects.create(
            season=season, manor=m, score=1200 + idx * 10, matches_played=3, is_virtual=False
        )

    u_whale = django_user_model.objects.create_user(username="ladder_lone_whale", password="password123")
    u_whale.last_login = now
    u_whale.save(update_fields=["last_login"])
    m_whale = get_manor(u_whale)
    m_whale.prestige = 200000
    m_whale.save(update_fields=["prestige"])
    _make_guest(m_whale, key="lone_whale_g1", level=100, force=2000, hp_bonus=20000)
    ArenaLadderParticipant.objects.create(season=season, manor=m_whale, score=2800, matches_played=10, is_virtual=False)

    benchmark = sample_real_ladder_benchmarks(season, now=now)
    assert benchmark.sample_count == 12
    # 孤立巨佬不会把顶部宿敌锚点直接拉飞到 100 级或超高战力
    assert benchmark.p98_avg_level <= 40
    assert benchmark.p98_guest_power <= int(benchmark.p90_guest_power * 1.35) + 1

    # 2. 25 人样本含 2 名离群巨佬：受 p90 * 1.35 护栏夹紧
    two_whales = [3000.0] * 23 + [15000.0, 15000.0]
    assert _robust_top_percentile(two_whales, 3600.0, p90_value=3000.0, p90_cap_ratio=1.35) == pytest.approx(4050.0)

    # 3. 30 人正常连续分布老服：稳健锚定真实 p95，不被过度压低
    mature_powers = [4000.0 + i * 150.0 for i in range(30)]
    p90_mature = mature_powers[int(round(29 * 0.90))]
    p95_mature = mature_powers[int(round(29 * 0.95))]
    assert _robust_top_percentile(mature_powers, 3600.0, p90_value=p90_mature, p90_cap_ratio=1.35) == pytest.approx(
        p95_mature
    )


@pytest.mark.django_db
def test_dedicated_rival_reserve_roster_tapers_xisuidan_and_extra_gears(django_user_model):
    import random

    from gameplay.services.arena.ladder_virtual import (
        LadderRealBenchmark,
        _eligible_gear_templates_by_slot,
        _eligible_guest_templates_by_rarity,
        _eligible_skills,
        _grow_single_dedicated_rival,
    )
    from guests.models import GearItem, GearSlot, GearTemplate

    u = django_user_model.objects.create_user(username="ladder_reserve_taper", password="password123")
    manor = get_manor(u)

    # 创建 12 名门客：前 10 名 80 级主力（已洗髓 6 次）、后 2 名 72 级副队（已洗髓 6 次）
    core_guests: list[Guest] = []
    reserve_guests: list[Guest] = []
    for idx in range(12):
        lvl = 80 if idx < 10 else 72
        g = _make_guest(manor, key=f"taper_g_{idx}", level=lvl, force=260, hp_bonus=500)
        g.xisuidan_used = 6
        g.save(update_fields=["xisuidan_used"])
        if idx < 10:
            core_guests.append(g)
        else:
            reserve_guests.append(g)

    # 提供 3 种饰品与 3 种器械模板，验证主力穿满 3 件、副队按 0.7 衰减至 2 件
    for i in range(3):
        GearTemplate.objects.create(
            key=f"taper_orn_{i}",
            name=f"灵玉佩{i}",
            slot=GearSlot.ORNAMENT,
            rarity=GuestRarity.PURPLE,
            required_level=40,
            defense_bonus=20,
        )
        GearTemplate.objects.create(
            key=f"taper_dev_{i}",
            name=f"神机弩{i}",
            slot=GearSlot.DEVICE,
            rarity=GuestRarity.PURPLE,
            required_level=40,
            attack_bonus=25,
        )

    mature_benchmark = LadderRealBenchmark(
        sample_count=30,
        p50_guest_count=12,
        p90_guest_count=20,
        p50_avg_level=70,
        p90_avg_level=85,
        p98_avg_level=90,
        p50_high_rarity_ratio=0.5,
        p90_high_rarity_ratio=0.9,
        p50_guest_power=6000,
        p90_guest_power=12000,
        p98_guest_power=15000,
        p50_xisuidan=4.0,
        p90_xisuidan=8.0,
        p50_gear_count=9.0,
        p90_gear_count=11.0,
    )

    _grow_single_dedicated_rival(
        manor_id=manor.id,
        quantile=0.95,
        benchmark=mature_benchmark,
        templates_by_rarity=_eligible_guest_templates_by_rarity(),
        gears_by_slot=_eligible_gear_templates_by_slot(),
        skill_pool=_eligible_skills(),
        catchup_ratio=0.3,
        rng=random.Random(123),
    )

    # 主力前 10 名：饰品 3 件、器械 3 件，且有核心门客继续洗髓到 7 次
    for g in core_guests:
        assert GearItem.objects.filter(guest=g, template__slot=GearSlot.ORNAMENT).count() == 3
        assert GearItem.objects.filter(guest=g, template__slot=GearSlot.DEVICE).count() == 3
    refreshed_core = list(Guest.objects.filter(pk__in=[g.pk for g in core_guests]))
    assert any(int(g.xisuidan_used) >= 7 for g in refreshed_core)

    # 副队第 11~12 名：饰品与器械均衰减为 2 件（int(3 * 0.7)），且洗髓已达副队上限 6 次不再继续洗髓
    for g in reserve_guests:
        g.refresh_from_db()
        assert GearItem.objects.filter(guest=g, template__slot=GearSlot.ORNAMENT).count() == 2
        assert GearItem.objects.filter(guest=g, template__slot=GearSlot.DEVICE).count() == 2
        assert int(g.xisuidan_used) == 6


@pytest.mark.django_db
def test_high_quantile_rival_prefers_archetype_fitting_skills_and_fixes_mismatch(django_user_model):
    import random

    from gameplay.services.arena.ladder_virtual import (
        _classify_skill_affinity,
        _skill_preference_weight,
        _sync_guest_skills_compliant,
    )
    from guests.models import GuestSkill, Skill, SkillKind

    u = django_user_model.objects.create_user(username="ladder_skill_pref_user", password="password123")
    manor = get_manor(u)
    # 构造一名高武高智都能过门槛的武力型门客，检验定位偏好与错配纠偏
    mil_guest = _make_guest(manor, key="pref_mil_g1", level=80, force=420, hp_bonus=1000)
    mil_guest.intellect = 380
    mil_guest.defense_stat = 280
    mil_guest.agility = 200
    mil_guest.save(update_fields=["intellect", "defense_stat", "agility"])

    mil_active_1 = Skill.objects.create(
        key="pref_mil_act_1",
        name="破军重斩",
        rarity=GuestRarity.PURPLE,
        kind=SkillKind.ACTIVE,
        required_force=200,
        damage_formula={"base": 800, "ally": {"force": 10.0}},
    )
    mil_active_2 = Skill.objects.create(
        key="pref_mil_act_2",
        name="裂阵枪法",
        rarity=GuestRarity.PURPLE,
        kind=SkillKind.ACTIVE,
        required_force=200,
        damage_formula={"base": 750, "ally": {"force": 9.5}},
    )
    mil_passive = Skill.objects.create(
        key="pref_mil_pas_1",
        name="血战怒意",
        rarity=GuestRarity.PURPLE,
        kind=SkillKind.PASSIVE,
        required_force=200,
        required_defense=150,
        passive_config={"triggers": [{"event": "on_hit"}]},
    )
    def_support = Skill.objects.create(
        key="pref_def_sup_1",
        name="奇正相护",
        rarity=GuestRarity.PURPLE,
        kind=SkillKind.ACTIVE,
        required_defense=150,
        passive_config={"active": {"kind": "support"}},
    )
    civil_active_1 = Skill.objects.create(
        key="pref_civ_act_1",
        name="焚天谋火",
        rarity=GuestRarity.PURPLE,
        kind=SkillKind.ACTIVE,
        required_intellect=200,
        damage_formula={"base": 800, "ally": {"intellect": 11.0}},
    )
    civil_active_2 = Skill.objects.create(
        key="pref_civ_act_2",
        name="九霄雷策",
        rarity=GuestRarity.PURPLE,
        kind=SkillKind.ACTIVE,
        required_intellect=200,
        damage_formula={"base": 780, "ally": {"intellect": 10.5}},
    )
    hybrid_active = Skill.objects.create(
        key="pref_hyb_act_1",
        name="文武双绝",
        rarity=GuestRarity.PURPLE,
        kind=SkillKind.ACTIVE,
        required_force=300,
        required_intellect=300,
        damage_formula={"base": 900, "ally_min": {"stats": ["force", "intellect"], "coefficient": 20}},
    )

    assert _classify_skill_affinity(mil_active_1) == "military"
    assert _classify_skill_affinity(civil_active_1) == "civil"
    assert _classify_skill_affinity(def_support) == "defense_support"
    assert _classify_skill_affinity(hybrid_active) == "hybrid"

    # 1. 权重校验：武将学武力主动技远高于错配谋略技，且已有 2 主动技时偏好被动/辅助技平衡结构
    w_mil = _skill_preference_weight(mil_active_1, mil_guest, existing_skills=[])
    w_civ = _skill_preference_weight(civil_active_1, mil_guest, existing_skills=[])
    assert w_mil > w_civ * 10
    w_pas_after_2_act = _skill_preference_weight(mil_passive, mil_guest, existing_skills=[mil_active_1, mil_active_2])
    w_act_after_2_act = _skill_preference_weight(mil_active_2, mil_guest, existing_skills=[mil_active_1, mil_active_2])
    assert w_pas_after_2_act > w_act_after_2_act

    # 2. 满槽错配纠偏：高分位武将身上残留 1 个虚拟错配谋略技 -> 未触顶战力时自动替换为本职业或辅助技能
    skill_pool = [mil_active_1, mil_active_2, mil_passive, def_support, civil_active_1, civil_active_2]
    for sk in skill_pool:
        ItemTemplate.objects.create(
            key=f"book_{sk.key}",
            name=f"{sk.name}秘籍",
            effect_type=ItemTemplate.EffectType.SKILL_BOOK,
            rarity=sk.rarity,
            tradeable=True,
            is_usable=True,
            effect_payload={"skill_key": sk.key},
        )
    GuestSkill.objects.create(guest=mil_guest, skill=mil_active_1, source=GuestSkill.Source.VIRTUAL)
    GuestSkill.objects.create(guest=mil_guest, skill=mil_active_2, source=GuestSkill.Source.VIRTUAL)
    GuestSkill.objects.create(guest=mil_guest, skill=civil_active_1, source=GuestSkill.Source.VIRTUAL)

    changed = _sync_guest_skills_compliant(
        guest=mil_guest,
        skill_pool=skill_pool,
        quantile=0.90,
        power_capped=False,
        rng=random.Random(77),
    )
    assert changed == 1
    learned_after = set(GuestSkill.objects.filter(guest=mil_guest).values_list("skill__key", flat=True))
    assert civil_active_1.key not in learned_after
    assert civil_active_2.key not in learned_after
    assert len(learned_after) == 3
    assert learned_after & {mil_passive.key, def_support.key}


@pytest.mark.django_db
def test_youxia_gradient_matchmaking_early_xiaowei_soft_landing_and_zero_defense_exclusion(django_user_model):
    import random

    from gameplay.services.arena.ladder_core import draw_ladder_candidates, get_or_create_active_ladder_season

    now = timezone.now()
    rules = load_arena_ladder_rules()
    season = get_or_create_active_ladder_season(now=now)

    # 构造己方新手（2 名 20 级门客，基础战力记作 P）
    u_me = django_user_model.objects.create_user(username="grad_me", password="password123")
    m_me = get_manor(u_me)
    m_me.prestige = 800
    m_me.save(update_fields=["prestige"])
    mg1 = _make_guest(m_me, key="grad_me_1", level=20, force=120, hp_bonus=500)
    mg2 = _make_guest(m_me, key="grad_me_2", level=20, force=120, hp_bonus=500)
    my_lineup = save_ladder_lineup(m_me, side="attack", team1_guest_ids=[mg1.id], team2_guest_ids=[mg2.id])
    my_power = int(my_lineup["total_power"])
    p_me = ArenaLadderParticipant.objects.create(
        season=season, manor=m_me, score=0, peak_score=0, tier_key="youxia", is_virtual=False
    )

    def _add_opp(
        tag: str,
        *,
        score: int,
        tier_key: str,
        level: int,
        force: int,
        hp_bonus: int,
        set_def: bool = True,
        single_guest: bool = False,
    ):
        u = django_user_model.objects.create(username=f"grad_{tag}")
        m = get_manor(u)
        m.prestige = 1200
        m.save(update_fields=["prestige"])
        pwr = 0
        if set_def:
            g1 = _make_guest(m, key=f"grad_{tag}_1", level=level, force=force, hp_bonus=hp_bonus)
            if single_guest:
                res = save_ladder_lineup(m, side="defense", team1_guest_ids=[g1.id], team2_guest_ids=[])
            else:
                g2 = _make_guest(m, key=f"grad_{tag}_2", level=level, force=force, hp_bonus=hp_bonus)
                res = save_ladder_lineup(m, side="defense", team1_guest_ids=[g1.id], team2_guest_ids=[g2.id])
            pwr = int(res["total_power"])
        ArenaLadderParticipant.objects.create(
            season=season, manor=m, score=score, peak_score=score, tier_key=tier_key, is_virtual=True
        )
        return m.id, pwr

    # 3 个无防守空壳 + 1 个防守门客已易主的失效空壳（验证不会在有效对手充足时被抽出来白嫖）
    empty_ids = {
        _add_opp(f"empty_{i}", score=100 + i * 50, tier_key="youxia", level=10, force=50, hp_bonus=0, set_def=False)[0]
        for i in range(3)
    }
    transferred_id, _ = _add_opp("transferred", score=260, tier_key="youxia", level=18, force=110, hp_bonus=400)
    buyer_u = django_user_model.objects.create(username="grad_buyer")
    buyer_m = get_manor(buyer_u)
    Guest.objects.filter(manor_id=transferred_id).update(manor=buyer_m)
    empty_ids.add(transferred_id)

    # 8 个极弱萌新木桩（~0.18x 战力，score 280~308，紧贴 0 分榜尾之上；验证游侠第 4 槽不会抽成送菜靶子）
    pinata_ids: set[int] = set()
    for i in range(8):
        pid, p_pwr = _add_opp(
            f"pinata_{i}",
            score=280 + i * 4,
            tier_key="youxia",
            level=2,
            force=20,
            hp_bonus=0,
            single_guest=True,
        )
        assert p_pwr < 0.50 * my_power
        pinata_ids.add(pid)

    # 1 个稳健可赢（~0.76x）、1 个势均力敌（~0.98x）、1 个小越级（~1.24x，落在游侠 1.05~1.32x 且在校尉软着陆 1.05x 之上）
    safe_id, safe_pwr = _add_opp("safe", score=450, tier_key="youxia", level=16, force=95, hp_bonus=300)
    even_id, even_pwr = _add_opp("even", score=720, tier_key="youxia", level=20, force=118, hp_bonus=480)
    stretch_id, stretch_pwr = _add_opp("stretch", score=860, tier_key="youxia", level=24, force=142, hp_bonus=650)
    assert 0.65 * my_power <= safe_pwr <= 0.84 * my_power
    assert 0.88 * my_power <= even_pwr <= 1.05 * my_power
    assert 1.19 * my_power <= stretch_pwr <= 1.32 * my_power

    # 36 个高战校尉大佬（32 名分布在 605~915，4 名在 970~1030），对齐当前县侯 600~1199 区间，使 950 分名次桶（含身后 +30）完全落在校尉群体内
    whale_ids: set[int] = set()
    whale_scores = [605 + i * 10 for i in range(32)] + [970, 990, 1010, 1030]
    for idx, sc in enumerate(whale_scores):
        wid, _ = _add_opp(
            f"whale_{idx}",
            score=sc,
            tier_key="xiaowei",
            level=85,
            force=900,
            hp_bonus=12000,
            single_guest=True,
        )
        whale_ids.add(wid)

    # 1. 游侠段 4 槽应覆盖：稳健可赢 + 势均力敌 + 小越级 + 名次冲刺，且 0 空壳命中、0 过弱木桩命中
    yx_cands = draw_ladder_candidates(season, p_me, now=now, rules=rules, rng=random.Random(19))
    assert len(yx_cands) == 4
    assert not (set(yx_cands) & empty_ids)
    assert not (set(yx_cands) & pinata_ids)
    assert safe_id in yx_cands
    assert even_id in yx_cands
    assert stretch_id in yx_cands

    # 2. 刚晋级第二段位（县侯 600~1199 分）初期（score=650 < 900）：软着陆保留 1 个贴合实力席位（0.78x~1.05x 优先高分 even_id），其余为正常竞争对手
    p_me.score = 650
    p_me.tier_key = "xiaowei"
    p_me.save(update_fields=["score", "tier_key"])
    xw_early_cands = draw_ladder_candidates(season, p_me, now=now, rules=rules, rng=random.Random(23))
    assert len(xw_early_cands) == 4
    assert not (set(xw_early_cands) & empty_ids)
    assert even_id in xw_early_cands
    assert sum(1 for cid in xw_early_cands if cid in whale_ids) == 3

    # 3. 县侯后半程（score=950 >= 900）：恢复纯名次段匹配，不再触发初期战力软着陆
    p_me.score = 950
    p_me.save(update_fields=["score"])
    xw_late_cands = draw_ladder_candidates(season, p_me, now=now, rules=rules, rng=random.Random(29))
    assert len(xw_late_cands) == 4
    assert not (set(xw_late_cands) & empty_ids)
    assert all(cid in whale_ids for cid in xw_late_cands)


@pytest.mark.django_db
def test_first_attack_lineup_save_auto_initializes_defense_and_shows_onboarding_sync_hints(client, django_user_model):
    u = django_user_model.objects.create_user(username="ladder_onboard_u", password="password123")
    m = get_manor(u)
    m.prestige = 600
    m.save(update_fields=["prestige"])
    g1 = _make_guest(m, key="onb_g1", level=12, force=80)
    g2 = _make_guest(m, key="onb_g2", level=10, force=70)
    g3 = _make_guest(m, key="onb_g3", level=9, force=65)

    client.force_login(u)

    # 1. 首进未配进攻阵容：展示醒目布阵引导条，且严禁出现「战力」文案
    r0 = client.get(reverse("gameplay:arena_ladder"))
    assert r0.status_code == 200
    html0 = r0.content.decode("utf-8")
    assert "尚未配置进攻双队阵容" in html0
    assert "前往快速布阵" in html0
    assert "战力" not in html0

    # 2. 首次保存进攻阵容且防守为空 -> 自动同步初始化防守阵容
    resp_save = client.post(
        reverse("gameplay:arena_ladder_save_lineup"),
        {"side": "attack", "team1_guest_ids": [g1.id], "team2_guest_ids": [g2.id]},
        follow=True,
    )
    assert resp_save.status_code == 200
    html1 = resp_save.content.decode("utf-8")
    assert "自动同步为初始防守阵容" in html1
    assert "尚未配置进攻双队阵容" not in html1
    def_ids = list(
        ArenaLadderLineupSlot.objects.filter(manor=m, side=ArenaLadderLineupSlot.Side.DEFENSE)
        .order_by("team_no", "slot_order")
        .values_list("guest_id", flat=True)
    )
    assert def_ids == [g1.id, g2.id]

    # 3. 再次修改进攻阵容时，已存在的防守阵容保持独立不被覆盖
    client.post(
        reverse("gameplay:arena_ladder_save_lineup"),
        {"side": "attack", "team1_guest_ids": [g1.id], "team2_guest_ids": [g3.id]},
    )
    def_ids_after = list(
        ArenaLadderLineupSlot.objects.filter(manor=m, side=ArenaLadderLineupSlot.Side.DEFENSE)
        .order_by("team_no", "slot_order")
        .values_list("guest_id", flat=True)
    )
    assert def_ids_after == [g1.id, g2.id]

    # 4. 门客升级/属性提升后，页面高亮提示同步门客最新属性；同步后提示消失
    g1.level = 16
    g1.force = 140
    g1.save(update_fields=["level", "force"])
    ctx_stale = build_ladder_page_context(m)
    assert ctx_stale["attack_lineup"]["needs_sync"] is True
    assert ctx_stale["attack_lineup"]["upgraded_count"] == 1
    assert ctx_stale["defense_lineup"]["needs_sync"] is True
    html_stale = client.get(reverse("gameplay:arena_ladder")).content.decode("utf-8")
    assert "名门客等级或属性已提升" in html_stale
    assert "战力" not in html_stale

    client.post(reverse("gameplay:arena_ladder_sync_lineup"), {"side": "attack"})
    ctx_synced = build_ladder_page_context(m)
    assert ctx_synced["attack_lineup"]["needs_sync"] is False
    assert ctx_synced["defense_lineup"]["needs_sync"] is True

    # 5. 若原防守阵容门客全部易主失效，重新保存进攻阵容时应原子自动重建有效防守阵容
    u_buyer = django_user_model.objects.create(username="ladder_onboard_buyer")
    m_buyer = get_manor(u_buyer)
    g4 = _make_guest(m, key="onb_g4", level=15, force=110)
    g2.manor = m_buyer
    g2.save(update_fields=["manor"])
    # 先把防守切到单将 g2（再易主后防守 0 有效门客）
    ArenaLadderLineupSlot.objects.filter(manor=m, side=ArenaLadderLineupSlot.Side.DEFENSE).exclude(guest=g2).delete()
    resp_rebuild = client.post(
        reverse("gameplay:arena_ladder_save_lineup"),
        {"side": "attack", "team1_guest_ids": [g1.id], "team2_guest_ids": [g4.id]},
        follow=True,
    )
    assert "自动同步为初始防守阵容" in resp_rebuild.content.decode("utf-8")
    rebuilt_def_ids = list(
        ArenaLadderLineupSlot.objects.filter(manor=m, side=ArenaLadderLineupSlot.Side.DEFENSE)
        .order_by("team_no", "slot_order")
        .values_list("guest_id", flat=True)
    )
    assert rebuilt_def_ids == [g1.id, g4.id]


@pytest.mark.django_db
def test_first_attack_save_redraws_stale_unplayed_candidates_for_free(client, django_user_model):
    now = timezone.now()
    season = get_or_create_active_ladder_season(now=now)

    # 创建 4 个低战（~500）与 4 个中高战（~3000）对手
    low_ids: set[int] = set()
    high_ids: set[int] = set()
    for i in range(4):
        ul = django_user_model.objects.create(username=f"redraw_low_{i}")
        ml = get_manor(ul)
        ml.prestige = 600
        ml.save(update_fields=["prestige"])
        gl = _make_guest(ml, key=f"rd_low_{i}", level=5, force=40, hp_bonus=0)
        save_ladder_lineup(ml, side="defense", team1_guest_ids=[gl.id], team2_guest_ids=[])
        ArenaLadderParticipant.objects.create(
            season=season, manor=ml, score=280 + i * 5, peak_score=280 + i * 5, tier_key="youxia", is_virtual=True
        )
        low_ids.add(ml.id)

        uh = django_user_model.objects.create(username=f"redraw_high_{i}")
        mh = get_manor(uh)
        mh.prestige = 2000
        mh.save(update_fields=["prestige"])
        gh1 = _make_guest(mh, key=f"rd_high_{i}_1", level=35, force=240, hp_bonus=1200)
        gh2 = _make_guest(mh, key=f"rd_high_{i}_2", level=35, force=240, hp_bonus=1200)
        save_ladder_lineup(mh, side="defense", team1_guest_ids=[gh1.id], team2_guest_ids=[gh2.id])
        ArenaLadderParticipant.objects.create(
            season=season, manor=mh, score=720 + i * 10, peak_score=720 + i * 10, tier_key="youxia", is_virtual=True
        )
        high_ids.add(mh.id)

    u = django_user_model.objects.create_user(username="redraw_newbie", password="password123")
    m = get_manor(u)
    m.prestige = 600
    m.save(update_fields=["prestige"])
    g1 = _make_guest(m, key="rd_me_1", level=5, force=40, hp_bonus=0)
    g2 = _make_guest(m, key="rd_me_2", level=5, force=40, hp_bonus=0)

    client.force_login(u)
    # 1. 玩家裸装首次 GET 进入页面 -> 按低战预估锁定了首批低战候选
    assert client.get(reverse("gameplay:arena_ladder")).status_code == 200
    p = ArenaLadderParticipant.objects.get(season=season, manor=m)
    initial_cands = list(p.candidate_manor_ids)
    assert len(initial_cands) == 4
    assert sum(1 for cid in initial_cands if cid in low_ids) >= 2

    # 2. 玩家出门强化门客后回来首次保存进攻阵容 -> 自动免费重抽候选匹配高战档位，不扣刷新次数
    for g in (g1, g2):
        g.level = 35
        g.force = 240
        g.defense_stat = 120
        g.agility = 80
        g.hp_bonus = 1200
        g.save(update_fields=["level", "force", "defense_stat", "agility", "hp_bonus"])
    client.post(
        reverse("gameplay:arena_ladder_save_lineup"),
        {"side": "attack", "team1_guest_ids": [g1.id], "team2_guest_ids": [g2.id]},
    )
    p.refresh_from_db()
    assert int(p.daily_refreshes_used) == 0
    assert sum(1 for cid in p.candidate_manor_ids if cid in high_ids) >= 3


@pytest.mark.django_db
def test_legacy_production_youxia_rookies_self_heal_and_profile_normalization(django_user_model):
    import random

    from gameplay.services.arena.ladder_virtual import (
        LadderRealBenchmark,
        _eligible_gear_templates_by_slot,
        _eligible_skills,
        _grow_single_dedicated_rival,
    )
    from gameplay.services.virtual_player_core.profile_store import normalize_dedicated_ladder_rookie_profiles
    from guests.models import GearItem, GearSlot, GearTemplate, GuestSkill, Skill, SkillKind

    now = timezone.now()
    season = get_or_create_active_ladder_season(now=now)

    # 准备黑/灰/绿模板 + 灰/绿装 + 虚拟技能
    tpl_black_map: list[GuestTemplate] = []
    for idx in range(4):
        tpl_black_map.append(
            GuestTemplate.objects.create(
                key=f"legacy_blk_{idx}",
                name=f"黑阶乡勇{idx}",
                archetype=GuestArchetype.MILITARY,
                rarity=GuestRarity.BLACK,
                base_attack=12,
                base_intellect=10,
                base_defense=10,
                base_agility=10,
                base_luck=5,
                base_hp=100,
                recruitable=True,
            )
        )
    gry_tpls: list[GuestTemplate] = []
    for idx in range(4):
        gry_tpls.append(
            GuestTemplate.objects.create(
                key=f"legacy_gry_{idx}",
                name=f"灰阶卒长{idx}",
                archetype=GuestArchetype.MILITARY,
                rarity=GuestRarity.GRAY,
                base_attack=22,
                base_intellect=16,
                base_defense=18,
                base_agility=16,
                base_luck=8,
                base_hp=250,
                recruitable=True,
            )
        )
    green_tpls: list[GuestTemplate] = []
    for idx in range(5):
        green_tpls.append(
            GuestTemplate.objects.create(
                key=f"legacy_grn_{idx}",
                name=f"绿阶偏将{idx}",
                archetype=GuestArchetype.MILITARY,
                rarity=GuestRarity.GREEN,
                base_attack=38,
                base_intellect=24,
                base_defense=30,
                base_agility=24,
                base_luck=10,
                base_hp=420,
                recruitable=True,
            )
        )
    GearTemplate.objects.create(
        key="legacy_gray_wpn",
        name="旧木枪",
        slot=GearSlot.WEAPON,
        rarity=GuestRarity.GRAY,
        required_level=1,
        attack_bonus=15,
    )
    green_wpn = GearTemplate.objects.create(
        key="legacy_green_wpn",
        name="精铁枪",
        slot=GearSlot.WEAPON,
        rarity=GuestRarity.GREEN,
        required_level=5,
        attack_bonus=60,
    )
    legacy_skill = Skill.objects.create(
        key="legacy_v_skill",
        name="旧版猛击",
        rarity=GuestRarity.GREEN,
        kind=SkillKind.ACTIVE,
        base_power=120,
    )

    # 模拟老服存量：25 名常驻新秀分布在旧 [0.05, 0.45) 区间且含非法 "early" 分段
    legacy_manors: list[Manor] = []
    for i in range(25):
        q = round(0.05 + 0.40 * (i / 25.0), 4)
        u = django_user_model.objects.create(username=f"legacy_rookie_{i}")
        m = get_manor(u)
        m.prestige = 700 + i * 50
        m.save(update_fields=["prestige"])
        old_band = "newbie" if q < 0.25 else ("early" if q < 0.35 else "middle")
        BotProfile.objects.create(
            manor=m,
            archetype="balanced",
            state=BotProfile.State.ACTIVE,
            prestige_band=old_band,
            target_prestige_band=old_band,
            current_prestige_band=old_band,
            growth_seed=100 + i,
            growth_stage=2,
            guest_count_target=10,
            next_growth_at=now + timedelta(days=3650),
            abandon_at=now + timedelta(days=3650),
            retire_at=now + timedelta(days=3650),
            engine_version=1,
            is_ladder_dedicated=True,
            ladder_target_quantile=q,
        )
        ArenaLadderParticipant.objects.create(
            season=season,
            manor=m,
            score=890 if i == 0 else 400,
            peak_score=890 if i == 0 else 400,
            tier_key="youxia",
            is_virtual=True,
        )
        legacy_manors.append(m)

    # 给最低分位老服假人（q=0.05）塞入旧版超标阵容：5 名 12 级绿将 + 绿武 + 虚拟技能 + 890 分
    lowest_manor = legacy_manors[0]
    for tpl in green_tpls:
        og = Guest.objects.create(
            manor=lowest_manor,
            template=tpl,
            level=12,
            force=90,
            intellect=40,
            defense_stat=60,
            agility=45,
            luck=10,
            current_hp=1200,
        )
        GearItem.objects.create(manor=lowest_manor, guest=og, template=green_wpn)
        GuestSkill.objects.create(guest=og, skill=legacy_skill, source=GuestSkill.Source.VIRTUAL)

    # 1. 验证 BotProfile 规范化幂等修复 "early" 非法分段 + 重映射旧 [0.05, 0.45) 窄区间到 [0.05, 0.49)
    updated_profiles = normalize_dedicated_ladder_rookie_profiles(rookie_quantile_threshold=0.50)
    assert updated_profiles > 0
    assert not BotProfile.objects.filter(is_ladder_dedicated=True, current_prestige_band="early").exists()
    max_q_after = max(
        float(q)
        for q in BotProfile.objects.filter(is_ladder_dedicated=True, ladder_target_quantile__lt=0.50).values_list(
            "ladder_target_quantile", flat=True
        )
    )
    assert max_q_after > 0.46
    # 二次调用严格幂等，0 写入
    assert normalize_dedicated_ladder_rookie_profiles(rookie_quantile_threshold=0.50) == 0

    # 2. 验证超标老服 Band-1 假人单轮自愈收敛：5 名 12 级绿将 -> 3 名黑/灰 4 级自然姓名新将，0 虚拟技能
    bench = LadderRealBenchmark(
        sample_count=10,
        p50_guest_count=12,
        p90_guest_count=20,
        p50_avg_level=50,
        p90_avg_level=80,
        p98_avg_level=90,
        p50_high_rarity_ratio=0.4,
        p90_high_rarity_ratio=0.8,
        p50_guest_power=4000,
        p90_guest_power=12000,
        p98_guest_power=16000,
        p50_xisuidan=2.0,
        p90_xisuidan=6.0,
        p50_gear_count=5.0,
        p90_gear_count=7.0,
    )
    tpls_by_r = {
        GuestRarity.BLACK: tpl_black_map,
        GuestRarity.GRAY: gry_tpls,
        GuestRarity.GREEN: green_tpls,
    }
    gears_by_s = _eligible_gear_templates_by_slot()
    skills_p = _eligible_skills()
    actions1 = _grow_single_dedicated_rival(
        manor_id=lowest_manor.id,
        quantile=0.05,
        benchmark=bench,
        templates_by_rarity=tpls_by_r,
        gears_by_slot=gears_by_s,
        skill_pool=skills_p,
        catchup_ratio=0.5,
        rng=random.Random(77),
    )
    assert actions1 > 0
    healed_guests = list(Guest.objects.filter(manor=lowest_manor).select_related("template"))
    assert len(healed_guests) == 3
    assert all(str(g.rarity) in {GuestRarity.BLACK, GuestRarity.GRAY} for g in healed_guests)
    assert all(3 <= int(g.level) <= 5 for g in healed_guests)
    assert all((g.custom_name or "").strip() for g in healed_guests)
    assert GuestSkill.objects.filter(guest__manor=lowest_manor, source=GuestSkill.Source.VIRTUAL).count() == 0
    assert GearItem.objects.filter(guest__manor=lowest_manor).count() == 0

    # 二次运行完全幂等，无多余折腾
    actions2 = _grow_single_dedicated_rival(
        manor_id=lowest_manor.id,
        quantile=0.05,
        benchmark=bench,
        templates_by_rarity=tpls_by_r,
        gears_by_slot=gears_by_s,
        skill_pool=skills_p,
        catchup_ratio=0.5,
        rng=random.Random(78),
    )
    assert actions2 == 0

    # 3. 验证老服超顶积分（890 分）在一次虚拟流动中立即钳回 Band-1 上限（<= 300 分）
    from gameplay.services.arena.ladder_virtual import simulate_virtual_ladder_circulation

    simulate_virtual_ladder_circulation(
        season,
        rules=load_arena_ladder_rules(),
        now=now,
        pairs=10,
        rng=random.Random(88),
    )
    p_lowest = ArenaLadderParticipant.objects.get(season=season, manor=lowest_manor)
    assert int(p_lowest.score) <= 300
