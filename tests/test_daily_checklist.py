from __future__ import annotations

from datetime import datetime, timedelta
from datetime import timezone as dt_timezone
from unittest.mock import patch

import pytest
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from core.exceptions import GameError
from core.utils.yaml_validators import validate_daily_checklist
from gameplay.constants import BUILDING_MAX_LEVELS, BuildingKeys
from gameplay.models import (
    ArenaLadderMatch,
    ArenaLadderSeason,
    Building,
    BuildingType,
    DailyChecklistRewardClaim,
    InventoryItem,
    ItemTemplate,
    MapResourceNode,
    MissionRun,
    MissionTemplate,
    PlayerTechnology,
    ResourceEvent,
    ResourceNodeOccupation,
    ResourceType,
    WorkAssignment,
    WorkTemplate,
)
from gameplay.services.daily_checklist import (
    claim_all_daily_checklist_milestones,
    claim_daily_checklist_milestone,
    compute_daily_checklist_progress,
    count_claimable_daily_checklist_milestones,
    get_daily_checklist_day_bounds,
    load_daily_checklist_config,
)
from gameplay.services.manor.core import ensure_manor
from guests.models import Guest, GuestArchetype, GuestRarity, GuestRecruitment, GuestTemplate, RecruitmentPool


def _ensure_reward_templates() -> dict[str, ItemTemplate]:
    specs = (
        ("fangdajing", "放大镜", ItemTemplate.EffectType.TOOL, "green"),
        ("recruitment_speedup_card", "招募加速卡", ItemTemplate.EffectType.TOOL, "blue"),
        ("chunqiu_coin", "春秋币", ItemTemplate.EffectType.RESOURCE, "blue"),
    )
    templates: dict[str, ItemTemplate] = {}
    for key, name, effect_type, rarity in specs:
        template, _ = ItemTemplate.objects.update_or_create(
            key=key,
            defaults={
                "name": name,
                "effect_type": effect_type,
                "rarity": rarity,
                "tradeable": True,
            },
        )
        templates[key] = template
    return templates


def _create_user_and_manor(django_user_model, username: str, password: str = "pass123"):
    user = django_user_model.objects.create_user(
        username=username,
        password=password,
        email=f"{username}@example.com",
        email_verified=True,
    )
    return user, ensure_manor(user)


def _create_recruitment(
    manor,
    pool,
    *,
    status=GuestRecruitment.Status.COMPLETED,
    started_at=None,
    source=GuestRecruitment.Source.PLAYER,
):
    now = started_at or timezone.now()
    rec = GuestRecruitment.objects.create(
        manor=manor,
        pool=pool,
        source=source,
        status=status,
        complete_at=now + timedelta(minutes=10),
    )
    if started_at is not None:
        GuestRecruitment.objects.filter(pk=rec.pk).update(started_at=started_at)
        rec.refresh_from_db()
    return rec


def _create_ladder_match(season, attacker_manor, defender_manor, *, created_at=None):
    match = ArenaLadderMatch.objects.create(
        season=season,
        attacker_manor=attacker_manor,
        defender_manor=defender_manor,
        attacker_won=True,
    )
    if created_at is not None:
        ArenaLadderMatch.objects.filter(pk=match.pk).update(created_at=created_at)
        match.refresh_from_db()
    return match


def _create_mission_run(manor, mission, *, started_at=None):
    run = MissionRun.objects.create(manor=manor, mission=mission)
    if started_at is not None:
        MissionRun.objects.filter(pk=run.pk).update(started_at=started_at)
        run.refresh_from_db()
    return run


def test_daily_checklist_yaml_config_and_validator():
    config = load_daily_checklist_config()
    assert len(config.tasks) == 6
    assert config.max_total_points == 140
    assert config.reward_cap_points == 100
    assert [(ms.key, ms.points, ms.items_dict) for ms in config.milestones] == [
        ("activity_50", 50, {"fangdajing": 1}),
        ("activity_80", 80, {"recruitment_speedup_card": 1}),
        ("activity_100", 100, {"chunqiu_coin": 1}),
    ]

    bad = validate_daily_checklist(
        {
            "tasks": [
                {
                    "key": "unknown_task",
                    "title": "未知",
                    "summary": "说明",
                    "action_label": "前往",
                    "target_count": 1,
                    "points_per_unit": 10,
                }
            ],
            "milestones": [
                {"key": "m1", "points": 20, "label": "20", "items": {"missing_item": 1}},
                {"key": "m1", "points": 10, "label": "10", "items": {"fangdajing": 1}},
            ],
        },
        item_keys={"fangdajing"},
    )
    assert not bad.is_valid
    messages = "\n".join(err.message for err in bad.errors)
    assert "unknown daily checklist task key" in messages
    assert "duplicate key" in messages
    assert "strictly increasing" in messages
    assert "unknown item_key" in messages


@pytest.mark.django_db
def test_all_six_tasks_scoring_caps_and_exclusions(django_user_model):
    now = timezone.now()
    yesterday = now - timedelta(days=1)

    _user, manor = _create_user_and_manor(django_user_model, "daily_progress_user")
    _opp_user, opp_manor = _create_user_and_manor(django_user_model, "daily_progress_opp")

    pool = RecruitmentPool.objects.create(
        key="daily_test_pool",
        name="殿试",
        tier=RecruitmentPool.Tier.DIANSHI,
    )
    # 4 valid draws today (capped at 3 -> 30 pts) + 1 failed today + 1 yesterday (ignored)
    for _ in range(3):
        _create_recruitment(manor, pool, status=GuestRecruitment.Status.COMPLETED, started_at=now)
    _create_recruitment(manor, pool, status=GuestRecruitment.Status.PENDING, started_at=now)
    _create_recruitment(manor, pool, status=GuestRecruitment.Status.FAILED, started_at=now)
    _create_recruitment(manor, pool, status=GuestRecruitment.Status.COMPLETED, started_at=yesterday)

    season = ArenaLadderSeason.objects.create(
        season_number=9901,
        season_key="daily_test_s1",
        starts_at=now - timedelta(days=5),
        ends_at=now + timedelta(days=30),
    )
    # 2 attacks today (20 pts) + 1 defense match today (ignored) + 1 attack yesterday (ignored)
    _create_ladder_match(season, manor, opp_manor, created_at=now)
    _create_ladder_match(season, manor, opp_manor, created_at=now)
    _create_ladder_match(season, opp_manor, manor, created_at=now)
    _create_ladder_match(season, manor, opp_manor, created_at=yesterday)

    mission = MissionTemplate.objects.create(key="daily_test_mission", name="日常试炼")
    # 4 runs today (capped at 3 -> 30 pts) + 1 yesterday (ignored)
    for _ in range(4):
        _create_mission_run(manor, mission, started_at=now)
    _create_mission_run(manor, mission, started_at=yesterday)

    guest_tpl = GuestTemplate.objects.create(
        key="daily_test_guest_tpl",
        name="门客甲",
        archetype=GuestArchetype.MILITARY,
        rarity=GuestRarity.GREEN,
    )
    guest = Guest.objects.create(manor=manor, template=guest_tpl)
    work_tpl = WorkTemplate.objects.create(key="daily_test_work", name="茶楼帮工")
    # 1 recalled today + 1 completed today -> both count (target 2 -> 20 pts)
    recalled = WorkAssignment.objects.create(
        manor=manor,
        guest=guest,
        work_template=work_tpl,
        status=WorkAssignment.Status.RECALLED,
        complete_at=now + timedelta(hours=2),
    )
    WorkAssignment.objects.filter(pk=recalled.pk).update(started_at=now)
    completed_work = WorkAssignment.objects.create(
        manor=manor,
        guest=guest,
        work_template=work_tpl,
        status=WorkAssignment.Status.COMPLETED,
        complete_at=now + timedelta(hours=2),
    )
    WorkAssignment.objects.filter(pk=completed_work.pk).update(started_at=now)
    # 1 recalled yesterday (ignored)
    yesterday_work = WorkAssignment.objects.create(
        manor=manor,
        guest=guest,
        work_template=work_tpl,
        status=WorkAssignment.Status.RECALLED,
        complete_at=yesterday + timedelta(hours=2),
    )
    WorkAssignment.objects.filter(pk=yesterday_work.pk).update(started_at=yesterday)

    # Technology: started today (10 pts)
    tech_event = ResourceEvent.objects.create(
        manor=manor,
        resource_type=ResourceType.SILVER,
        delta=-8000,
        reason=ResourceEvent.Reason.TECH_UPGRADE,
        note="升级行军术",
    )
    ResourceEvent.objects.filter(pk=tech_event.pk).update(created_at=now)

    # Resource node: reinforcement ignored; retreated enroute + marching today both count (capped at 1 -> 10 pts)
    node = MapResourceNode.objects.create(
        template_key="silver_mine_1",
        name="初级银矿",
        tier=1,
        expires_at=now + timedelta(hours=12),
    )
    ResourceNodeOccupation.objects.create(
        node=node,
        manor=manor,
        status=ResourceNodeOccupation.Status.MARCHING,
        is_reinforcement=True,
        started_at=now,
    )
    ResourceNodeOccupation.objects.create(
        node=node,
        manor=manor,
        status=ResourceNodeOccupation.Status.RETREATED,
        end_reason=ResourceNodeOccupation.EndReason.RETREATED_ENROUTE,
        is_reinforcement=False,
        started_at=now,
    )
    ResourceNodeOccupation.objects.create(
        node=node,
        manor=manor,
        status=ResourceNodeOccupation.Status.MARCHING,
        is_reinforcement=False,
        started_at=now,
    )
    # yesterday retreated enroute (ignored)
    ResourceNodeOccupation.objects.create(
        node=node,
        manor=manor,
        status=ResourceNodeOccupation.Status.RETREATED,
        end_reason=ResourceNodeOccupation.EndReason.RETREATED_ENROUTE,
        is_reinforcement=False,
        started_at=yesterday,
    )

    snapshot = compute_daily_checklist_progress(manor, now=now)
    by_key = {item.config.key: item for item in snapshot.tasks}

    assert by_key["guest_recruitment"].current_count == 4
    assert by_key["guest_recruitment"].capped_count == 3
    assert by_key["guest_recruitment"].earned_points == 30
    assert by_key["guest_recruitment"].is_completed is True

    assert by_key["arena_ladder"].current_count == 2
    assert by_key["arena_ladder"].earned_points == 20
    assert by_key["arena_ladder"].is_completed is False

    assert by_key["personal_mission"].current_count == 4
    assert by_key["personal_mission"].earned_points == 30

    assert by_key["work"].current_count == 2
    assert by_key["work"].capped_count == 2
    assert by_key["work"].earned_points == 20
    assert by_key["work"].is_completed is True

    assert by_key["technology_upgrade"].current_count == 1
    assert by_key["technology_upgrade"].earned_points == 20

    assert by_key["resource_node"].current_count == 2
    assert by_key["resource_node"].capped_count == 1
    assert by_key["resource_node"].earned_points == 10
    assert by_key["resource_node"].is_completed is True

    # 30 + 20 + 30 + 20 + 20 + 10 = 130 (> 100 even with only 2/3 ladder matches!)
    assert snapshot.total_points == 130
    assert snapshot.max_total_points == 140
    assert snapshot.claimable_milestone_keys == frozenset({"activity_50", "activity_80", "activity_100"})


@pytest.mark.django_db
def test_ongoing_tech_upgrade_and_resource_node_occupation_auto_credit(django_user_model):
    now = timezone.now()
    yesterday = now - timedelta(days=1)
    _user, manor = _create_user_and_manor(django_user_model, "daily_ongoing_user")

    PlayerTechnology.objects.create(
        manor=manor,
        tech_key="march_art",
        level=5,
        is_upgrading=True,
        upgrade_complete_at=now + timedelta(days=2),
    )
    node = MapResourceNode.objects.create(
        template_key="silver_mine_2",
        name="中级银矿",
        tier=2,
        expires_at=now + timedelta(hours=12),
    )
    ResourceNodeOccupation.objects.create(
        node=node,
        manor=manor,
        status=ResourceNodeOccupation.Status.OCCUPYING,
        is_reinforcement=False,
        started_at=yesterday,
        occupied_at=yesterday,
    )

    snapshot = compute_daily_checklist_progress(manor, now=now)
    by_key = {item.config.key: item for item in snapshot.tasks}

    assert by_key["technology_upgrade"].is_completed is True
    assert by_key["technology_upgrade"].earned_points == 20
    assert by_key["technology_upgrade"].status_note != ""

    assert by_key["resource_node"].is_completed is True
    assert by_key["resource_node"].earned_points == 10
    assert by_key["resource_node"].status_note != ""


@pytest.mark.django_db
def test_claim_milestones_bound_items_idempotency_and_next_day_reset(django_user_model):
    now = timezone.now()
    _ensure_reward_templates()
    _user, manor = _create_user_and_manor(django_user_model, "daily_claim_user")

    pool = RecruitmentPool.objects.create(key="daily_claim_pool", name="领奖卡池")
    mission = MissionTemplate.objects.create(key="daily_claim_mission", name="领奖任务")

    # 40 points: 3 recruitments (30) + 1 mission (10) -> below 50
    for _ in range(3):
        _create_recruitment(manor, pool, started_at=now)
    _create_mission_run(manor, mission, started_at=now)

    with pytest.raises(GameError, match="今日活跃度不足"):
        claim_daily_checklist_milestone(manor, "activity_50", now=now)

    # Reach 50 points (+1 mission) -> claim activity_50
    _create_mission_run(manor, mission, started_at=now)
    first_result = claim_daily_checklist_milestone(manor, "activity_50", now=now)
    assert first_result["granted_items"] == {"fangdajing": 1}

    fangdajing_row = InventoryItem.objects.get(manor=manor, template__key="fangdajing")
    assert fangdajing_row.quantity == 1
    assert fangdajing_row.bound_quantity == 1

    # Duplicate claim rejected
    with pytest.raises(GameError, match="今日奖励已领取"):
        claim_daily_checklist_milestone(manor, "activity_50", now=now)

    # Push to 110 points (+1 mission -> 60, +3 ladder -> 90, +1 tech -> 110)
    _create_mission_run(manor, mission, started_at=now)
    _opp_user, opp_manor = _create_user_and_manor(django_user_model, "daily_claim_opp")
    season = ArenaLadderSeason.objects.create(
        season_number=9902,
        season_key="daily_claim_s1",
        starts_at=now - timedelta(days=1),
        ends_at=now + timedelta(days=30),
    )
    for _ in range(3):
        _create_ladder_match(season, manor, opp_manor, created_at=now)
    tech_event = ResourceEvent.objects.create(
        manor=manor,
        resource_type=ResourceType.SILVER,
        delta=-8000,
        reason=ResourceEvent.Reason.TECH_UPGRADE,
    )
    ResourceEvent.objects.filter(pk=tech_event.pk).update(created_at=now)

    assert count_claimable_daily_checklist_milestones(manor, now=now) == 2

    batch_result = claim_all_daily_checklist_milestones(manor, now=now)
    assert batch_result["claimed_keys"] == ["activity_80", "activity_100"]
    assert batch_result["granted_items"] == {"recruitment_speedup_card": 1, "chunqiu_coin": 1}

    speedup_row = InventoryItem.objects.get(manor=manor, template__key="recruitment_speedup_card")
    coin_row = InventoryItem.objects.get(manor=manor, template__key="chunqiu_coin")
    assert speedup_row.quantity == 1 and speedup_row.bound_quantity == 1
    assert coin_row.quantity == 1 and coin_row.bound_quantity == 1

    assert count_claimable_daily_checklist_milestones(manor, now=now) == 0
    with pytest.raises(GameError, match="暂无可领取"):
        claim_all_daily_checklist_milestones(manor, now=now)

    # Next day resets completely
    tomorrow = now + timedelta(days=1)
    tomorrow_snapshot = compute_daily_checklist_progress(manor, now=tomorrow)
    assert tomorrow_snapshot.total_points == 0
    assert tomorrow_snapshot.claimed_milestone_keys == frozenset()


@pytest.mark.django_db
def test_daily_checklist_views_sidebar_badge_and_profile_redirect(django_user_model):
    _ensure_reward_templates()
    user, manor = _create_user_and_manor(django_user_model, "daily_view_user")
    pool = RecruitmentPool.objects.create(key="daily_view_pool", name="页面卡池", cooldown_seconds=600)
    mission = MissionTemplate.objects.create(key="daily_view_mission", name="页面任务")
    now = timezone.now()

    # Create 60 points (3 recruitments + 3 missions) so activity_50 is claimable
    for _ in range(3):
        _create_recruitment(manor, pool, started_at=now)
        _create_mission_run(manor, mission, started_at=now)

    client = Client()
    anon_resp = client.get(reverse("gameplay:daily_checklist"))
    assert anon_resp.status_code == 302

    assert client.login(username=user.username, password="pass123") is True

    # Homepage sidebar shows 每日必做(1) and no longer links to accounts:profile
    home_resp = client.get(reverse("home"))
    assert home_resp.status_code == 200
    home_html = home_resp.content.decode("utf-8")
    assert f'href="{reverse("gameplay:daily_checklist")}"' in home_html
    assert "每日必做(1)" in home_html
    assert f'href="{reverse("accounts:profile")}"' not in home_html
    assert "<title>春秋乱世庄园主</title>" in home_html

    # /accounts/profile/ redirects to gameplay:settings
    profile_resp = client.get(reverse("accounts:profile"))
    assert profile_resp.status_code == 302
    assert profile_resp.url == reverse("gameplay:settings")

    # GET daily checklist is strictly read-only and displays all 6 tasks & jump URLs
    before_claims = DailyChecklistRewardClaim.objects.filter(manor=manor).count()
    page_resp = client.get(reverse("gameplay:daily_checklist"))
    assert page_resp.status_code == 200
    assert DailyChecklistRewardClaim.objects.filter(manor=manor).count() == before_claims
    page_html = page_resp.content.decode("utf-8")
    assert "<title>春秋乱世庄园主</title>" in page_html
    for label in ("门客招募", "群雄逐鹿", "个人任务", "门客打工", "建筑/科技升级", "资源点占领"):
        assert label in page_html
    for url in (
        reverse("gameplay:recruitment_hall"),
        reverse("gameplay:arena_ladder"),
        reverse("gameplay:tasks"),
        reverse("gameplay:work"),
        reverse("gameplay:dashboard"),
        f"{reverse('gameplay:map')}?region=resource_nodes",
    ):
        assert url in page_html
    assert reverse("guests:recruit") not in page_html
    assert "村募、乡试、会试或殿试" in page_html
    assert client.get(reverse("gameplay:recruitment_hall")).status_code == 200

    # POST claim milestone succeeds and removes sidebar claimable badge
    claim_resp = client.post(
        reverse("gameplay:claim_daily_checklist_milestone"),
        {"milestone_key": "activity_50"},
        follow=True,
    )
    assert claim_resp.status_code == 200
    assert "放大镜×1（绑定）" in claim_resp.content.decode("utf-8")

    home_after = client.get(reverse("home")).content.decode("utf-8")
    assert "每日必做(1)" not in home_after
    assert "每日必做" in home_after


@pytest.mark.django_db
def test_midnight_reset_boundary_overdue_exclusion_and_single_clock_read(django_user_model):
    _ensure_reward_templates()
    _user, manor = _create_user_and_manor(django_user_model, "daily_midnight_user")
    pool = RecruitmentPool.objects.create(key="daily_midnight_pool", name="零点卡池")
    mission = MissionTemplate.objects.create(key="daily_midnight_mission", name="零点任务")

    # 2026-12-22 23:59:59+08:00 == 2026-12-22 15:59:59 UTC
    before_midnight = datetime(2026, 12, 22, 15, 59, 59, tzinfo=dt_timezone.utc)
    # 2026-12-23 00:00:00+08:00 == 2026-12-22 16:00:00 UTC
    at_midnight = datetime(2026, 12, 22, 16, 0, 0, tzinfo=dt_timezone.utc)

    start_before, end_before, date_before = get_daily_checklist_day_bounds(before_midnight)
    start_after, end_after, date_after = get_daily_checklist_day_bounds(at_midnight)
    assert date_before.isoformat() == "2026-12-22"
    assert date_after.isoformat() == "2026-12-23"
    assert end_before == start_after
    assert start_after < end_after

    # 60 points earned right at 23:59:59+08:00
    for _ in range(3):
        _create_recruitment(manor, pool, started_at=before_midnight)
        _create_mission_run(manor, mission, started_at=before_midnight)

    # Already-finished overdue tech and occupation waiting for Celery must NOT credit into the new day
    PlayerTechnology.objects.create(
        manor=manor,
        tech_key="march_art",
        level=3,
        is_upgrading=True,
        upgrade_complete_at=before_midnight,
    )
    node = MapResourceNode.objects.create(
        template_key="midnight_node",
        name="零点矿点",
        tier=1,
        expires_at=at_midnight + timedelta(hours=6),
    )
    ResourceNodeOccupation.objects.create(
        node=node,
        manor=manor,
        status=ResourceNodeOccupation.Status.OCCUPYING,
        is_reinforcement=False,
        started_at=before_midnight - timedelta(hours=2),
        occupied_at=before_midnight - timedelta(hours=1),
        max_hold_until=before_midnight,
    )

    # 70 points on 2026-12-22: 3 recruitments (30) + 3 missions (30) + 1 resource node dispatched at 21:59:59 (10)
    snap_before = compute_daily_checklist_progress(manor, now=before_midnight)
    assert snap_before.stat_date == date_before
    assert snap_before.total_points == 70
    assert snap_before.claimable_milestone_keys == frozenset({"activity_50"})

    # Exactly at 00:00:00+08:00 everything resets to 0, overdue items ignored, yesterday's reward cannot be claimed
    snap_after = compute_daily_checklist_progress(manor, now=at_midnight)
    assert snap_after.stat_date == date_after
    assert snap_after.total_points == 0
    assert snap_after.claimable_milestone_keys == frozenset()
    with pytest.raises(GameError, match="今日活跃度不足"):
        claim_daily_checklist_milestone(manor, "activity_50", now=at_midnight)

    # Even if wall clock crosses midnight between internal reads, count_claimable reads timezone.now() only once
    DailyChecklistRewardClaim.objects.create(
        manor=manor,
        stat_date=date_before,
        milestone_key="activity_50",
        activity_points=70,
        reward_snapshot={"bound_items": {"fangdajing": 1}},
    )
    with patch(
        "gameplay.services.daily_checklist.timezone.now",
        side_effect=[before_midnight, at_midnight],
    ) as mock_now:
        # On 2026-12-22 activity_50 is claimed (60 pts -> 0 claimable); must NOT mix 2026-12-22 claims with 2026-12-23
        assert count_claimable_daily_checklist_milestones(manor) == 0
        assert mock_now.call_count == 1


@pytest.mark.django_db
def test_recalled_work_and_retreated_resource_node_count_alone(django_user_model):
    now = timezone.now()
    yesterday = now - timedelta(days=1)
    _user, manor = _create_user_and_manor(django_user_model, "daily_cancel_alone_user")

    guest_tpl = GuestTemplate.objects.create(
        key="daily_cancel_guest_tpl",
        name="门客乙",
        archetype=GuestArchetype.MILITARY,
        rarity=GuestRarity.GREEN,
    )
    guest = Guest.objects.create(manor=manor, template=guest_tpl)
    work_tpl = WorkTemplate.objects.create(key="daily_cancel_work", name="杂货帮工")
    recalled = WorkAssignment.objects.create(
        manor=manor,
        guest=guest,
        work_template=work_tpl,
        status=WorkAssignment.Status.RECALLED,
        complete_at=now + timedelta(hours=1),
    )
    WorkAssignment.objects.filter(pk=recalled.pk).update(started_at=now)

    node = MapResourceNode.objects.create(
        template_key="daily_cancel_node",
        name="撤退矿点",
        tier=1,
        expires_at=now + timedelta(hours=12),
    )
    ResourceNodeOccupation.objects.create(
        node=node,
        manor=manor,
        status=ResourceNodeOccupation.Status.RETREATED,
        end_reason=ResourceNodeOccupation.EndReason.RETREATED_ENROUTE,
        is_reinforcement=False,
        started_at=now,
    )
    # Reinforcement and FAILED still excluded
    ResourceNodeOccupation.objects.create(
        node=node,
        manor=manor,
        status=ResourceNodeOccupation.Status.MARCHING,
        is_reinforcement=True,
        started_at=now,
    )
    ResourceNodeOccupation.objects.create(
        node=node,
        manor=manor,
        status=ResourceNodeOccupation.Status.FAILED,
        is_reinforcement=False,
        started_at=now,
    )
    # Yesterday records do not carry over
    old_recalled = WorkAssignment.objects.create(
        manor=manor,
        guest=guest,
        work_template=work_tpl,
        status=WorkAssignment.Status.RECALLED,
        complete_at=yesterday + timedelta(hours=1),
    )
    WorkAssignment.objects.filter(pk=old_recalled.pk).update(started_at=yesterday)

    snapshot = compute_daily_checklist_progress(manor, now=now)
    by_key = {item.config.key: item for item in snapshot.tasks}

    # Work now requires 2 daily starts; 1 recalled work grants 10 pts (1/2)
    assert by_key["work"].current_count == 1
    assert by_key["work"].is_completed is False
    assert by_key["work"].earned_points == 10

    assert by_key["resource_node"].current_count == 1
    assert by_key["resource_node"].is_completed is True
    assert by_key["resource_node"].earned_points == 10

    assert snapshot.total_points == 20

    # A second recalled work today completes the 2/2 daily requirement (20 pts)
    recalled_second = WorkAssignment.objects.create(
        manor=manor,
        guest=guest,
        work_template=work_tpl,
        status=WorkAssignment.Status.RECALLED,
        complete_at=now + timedelta(hours=1),
    )
    WorkAssignment.objects.filter(pk=recalled_second.pk).update(started_at=now)
    snapshot_after = compute_daily_checklist_progress(manor, now=now)
    work_after = next(item for item in snapshot_after.tasks if item.config.key == "work")
    assert work_after.current_count == 2
    assert work_after.is_completed is True
    assert work_after.earned_points == 20
    assert snapshot_after.total_points == 30


@pytest.mark.django_db
def test_building_upgrade_event_ongoing_overdue_cancel_and_max_level_rules(django_user_model):
    now = timezone.now()
    _user, manor = _create_user_and_manor(django_user_model, "daily_building_user")
    citang_type, _ = BuildingType.objects.update_or_create(
        key=BuildingKeys.CITANG,
        defaults={"name": "祠堂"},
    )
    building, _ = Building.objects.update_or_create(
        manor=manor,
        building_type=citang_type,
        defaults={"level": 1, "is_upgrading": False, "upgrade_complete_at": None},
    )

    # Generic legacy UPGRADE_COST (e.g. smithy/arena) must NOT count
    legacy_evt = ResourceEvent.objects.create(
        manor=manor,
        resource_type=ResourceType.SILVER,
        delta=-5000,
        reason=ResourceEvent.Reason.UPGRADE_COST,
        note="竞技场报名",
    )
    ResourceEvent.objects.filter(pk=legacy_evt.pk).update(created_at=now)
    # Overdue building upgrade waiting for Celery must NOT auto-credit
    building.is_upgrading = True
    building.upgrade_complete_at = now - timedelta(minutes=5)
    building.save(update_fields=["is_upgrading", "upgrade_complete_at"])

    snap_excluded = compute_daily_checklist_progress(manor, now=now)
    item_excluded = next(item for item in snap_excluded.tasks if item.config.key == "technology_upgrade")
    assert item_excluded.is_completed is False
    assert item_excluded.earned_points == 0

    # Active ongoing building upgrade auto-credits 20 pts
    building.upgrade_complete_at = now + timedelta(hours=2)
    building.save(update_fields=["upgrade_complete_at"])
    snap_ongoing = compute_daily_checklist_progress(manor, now=now)
    item_ongoing = next(item for item in snap_ongoing.tasks if item.config.key == "technology_upgrade")
    assert item_ongoing.is_completed is True
    assert item_ongoing.earned_points == 20
    assert "正在升级" in item_ongoing.status_note

    # Clear ongoing flag; dual-resource BUILDING_UPGRADE spend + cancel refund still counts as 1/1 (20 pts)
    building.is_upgrading = False
    building.upgrade_complete_at = None
    building.save(update_fields=["is_upgrading", "upgrade_complete_at"])
    for resource_type in (ResourceType.SILVER, ResourceType.GRAIN):
        evt = ResourceEvent.objects.create(
            manor=manor,
            resource_type=resource_type,
            delta=-3000,
            reason=ResourceEvent.Reason.BUILDING_UPGRADE,
            note="祠堂",
        )
        ResourceEvent.objects.filter(pk=evt.pk).update(created_at=now)
    refund = ResourceEvent.objects.create(
        manor=manor,
        resource_type=ResourceType.SILVER,
        delta=2400,
        reason=ResourceEvent.Reason.BUILDING_UPGRADE,
        note="取消升级祠堂退还80%",
    )
    ResourceEvent.objects.filter(pk=refund.pk).update(created_at=now)

    snap_started = compute_daily_checklist_progress(manor, now=now)
    item_started = next(item for item in snap_started.tasks if item.config.key == "technology_upgrade")
    assert item_started.current_count == 1
    assert item_started.is_completed is True
    assert item_started.earned_points == 20

    # All-maxed check requires BOTH buildings and technologies at max level
    ResourceEvent.objects.filter(manor=manor, reason=ResourceEvent.Reason.BUILDING_UPGRADE).delete()
    with patch(
        "gameplay.services.daily_checklist.load_technology_templates",
        return_value={"technologies": [{"key": "march_art", "max_level": 10}]},
    ):
        PlayerTechnology.objects.create(manor=manor, tech_key="march_art", level=10)
        snap_tech_only_max = compute_daily_checklist_progress(manor, now=now)
        item_tech_only = next(item for item in snap_tech_only_max.tasks if item.config.key == "technology_upgrade")
        assert item_tech_only.is_completed is False

        for building_type in BuildingType.objects.filter(key__in=BUILDING_MAX_LEVELS.keys()):
            Building.objects.update_or_create(
                manor=manor,
                building_type=building_type,
                defaults={"level": BUILDING_MAX_LEVELS[str(building_type.key)]},
            )
        snap_both_max = compute_daily_checklist_progress(manor, now=now)
        item_both_max = next(item for item in snap_both_max.tasks if item.config.key == "technology_upgrade")
        assert item_both_max.is_completed is True
        assert item_both_max.earned_points == 20
        assert "全部满级" in item_both_max.status_note
