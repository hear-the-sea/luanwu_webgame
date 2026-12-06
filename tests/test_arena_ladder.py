from __future__ import annotations

from datetime import timedelta
from uuid import uuid4

import pytest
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
def test_prestige_gate_and_homepage_official_title(django_user_model):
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

    invalidate_manor_ladder_tier_cache(m1.id)
    assert get_manor_ladder_official_title(m1)["label"] == "游侠"

    # 问鼎需要 >= 2500 且 Top 50；初始 0 分，赛季末按 旧分 * 0.5 软重置
    rules = load_arena_ladder_rules()
    assert rules["season"]["initial_score"] == 0
    assert resolve_tier_for_score(2600, rank=50, rules=rules)["key"] == "wending"
    assert resolve_tier_for_score(2600, rank=51, rules=rules)["key"] == "fangbo"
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

    # 补买次数：第 1 次 20 角斗币，第 2 次 30 角斗币，第 3 次拒绝
    b1 = buy_extra_ladder_challenge(m_atk)
    assert b1["cost_coins"] == 20
    b2 = buy_extra_ladder_challenge(m_atk)
    assert b2["cost_coins"] == 30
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
    # 2200 软重置为 2200 * 0.5 = 1100（原门槛下为游侠）
    assert p_win_next.score == 1100
    assert p_win_next.tier_key == "youxia"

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
def test_arena_ladder_page_and_home_sidebar_render(client, django_user_model):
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
    assert "游侠" in html
    assert "群雄逐鹿" in html
    assert "全服群雄榜" in html
    assert "前 10 名" in html
    assert "庄园名：" in html
    assert "ladder-opp-name" in html
    assert "ladder-opp-card" in html
    assert "击败 +20 分" in html
    assert "当前段位日结奖励" not in html
    assert "刷新对手（剩余" in html
    assert "免费刷新对手" not in html
    assert "排名越靠前涨幅越高" not in html
    assert "悬停头像查看名称" not in html
    assert "同步拍摄所有已选门客" not in html
    assert "保存进攻/防守阵容快照后门客属性将固定。" in html
    assert "同步最新属性快照" not in html
    assert "同步门客最新属性" in html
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
    assert "<label>您的官职:</label> <span>平民</span>" in home_html2

    # 赢得积分后主页侧栏晋升纯文字「游侠」（不带徽章样式）
    participant.score = 20
    participant.save(update_fields=["score"])
    from gameplay.services.arena.ladder_core import invalidate_manor_ladder_tier_cache

    invalidate_manor_ladder_tier_cache(manor.id)
    home_resp3 = client.get(reverse("home"))
    assert home_resp3.status_code == 200
    home_html3 = home_resp3.content.decode("utf-8")
    assert "<label>您的官职:</label> <span>游侠</span>" in home_html3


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
    low_weapon = GearTemplate.objects.create(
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
    worn_keys = set(GearItem.objects.filter(guest=guest).values_list("template__key", flat=True))
    # 越级 80 级橙武已被清理替换为合规 10 级武器，且成功穿上鞋子 shoes
    assert high_weapon.key not in worn_keys
    assert low_weapon.key in worn_keys
    assert "test_shoes_lv10" in worn_keys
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
    worn_keys_after = set(GearItem.objects.filter(guest=guest).values_list("template__key", flat=True))
    assert high_weapon.key in worn_keys_after
    assert "test_orn_lv10" in worn_keys_after
    assert "test_dev_lv10" in worn_keys_after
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
def test_ladder_promotion_shield_preserved_across_non_settlement_sync_and_0_score_cache_invalidated(django_user_model):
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
        p.score = 1200
        p.save(update_fields=["score"])
        sync_participant_tier_locked(season, p, allow_shield=True, rules=rules)
    p.refresh_from_db()
    assert p.tier_key == "xiaowei"
    assert p.promotion_shield_remaining == 2

    # 跌破 1200 分：先模拟非结算只读/预检同步 allow_shield=False，护盾应保持 2 层且段位不变
    p.score = 1180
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
    # 1. 验证普通复用虚拟池按三档声望分层配额抽取，不会全抽满级 mythic 大佬
    created_bands = [
        ("newbie", 600),
        ("newbie", 700),
        ("early", 1200),
        ("middle", 3000),
        ("veteran", 6000),
        ("mythic", 30000),
        ("mythic", 40000),
        ("mythic", 50000),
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
    picked_prestiges = [int(m.prestige) for m, _ in picked_ordinary]
    assert any(p <= 1200 for p in picked_prestiges), "游侠托底必须包含 newbie/early 低声望普通 Bot"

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

    # 准备灰/绿/蓝/紫门客模板
    for rarity, prefix in (
        (GuestRarity.GRAY, "rk_gray"),
        (GuestRarity.GREEN, "rk_green"),
        (GuestRarity.BLUE, "rk_blue"),
        (GuestRarity.PURPLE, "rk_purple"),
    ):
        for idx in range(6):
            GuestTemplate.objects.get_or_create(
                key=f"{prefix}_{idx}",
                defaults={
                    "name": f"{prefix}_{idx}",
                    "rarity": rarity,
                    "archetype": GuestArchetype.MILITARY,
                    "base_attack": 30,
                    "base_intellect": 15,
                    "base_defense": 25,
                    "base_agility": 20,
                    "base_luck": 10,
                    "base_hp": 1200,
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

    # 将第 1 个常驻新秀设为初入江湖（quantile=0.08），验证其门客数 4~5 名、仅灰/绿、6~12 级且绝不触发自动修炼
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
    assert 4 <= len(first_guests) <= 5
    assert all(g.rarity in {GuestRarity.GRAY, GuestRarity.GREEN} for g in first_guests)
    assert all(6 <= int(g.level) <= 12 for g in first_guests)
    # 排位专属新秀严禁被全局自动修炼推向 100 级
    assert ensure_auto_training(first_guests[0], now=now) is False
    first_guests[0].refresh_from_db()
    assert first_guests[0].training_complete_at is None

    # 同步所有 4 名新秀上阵，并验证虚拟对局模拟后积分始终被软封顶在游侠段（<= 900）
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
