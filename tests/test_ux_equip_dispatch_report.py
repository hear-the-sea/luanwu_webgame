from __future__ import annotations

import pytest
from django.test import RequestFactory
from django.urls import reverse
from django.utils import timezone

from gameplay.models import ItemTemplate, MissionTemplate, WorkAssignment, WorkTemplate
from gameplay.templatetags.gameplay_extras import work_duration_hours
from gameplay.utils.resource_calculator import calculate_travel_time
from guests.models import Guest, GuestArchetype, GuestRarity, GuestSkill, GuestStatus, GuestTemplate, Skill
from guests.utils.equipment_utils import get_gear_template_set_info_map


def _create_work_chest_templates() -> None:
    for key, name in (
        ("work_chest_small", "打工宝箱（小）"),
        ("work_chest_medium", "打工宝箱（中）"),
        ("work_chest_large", "打工宝箱（大）"),
    ):
        ItemTemplate.objects.get_or_create(
            key=key,
            defaults={"name": name, "effect_type": ItemTemplate.EffectType.LOOT_BOX},
        )


def test_work_duration_hours_filter():
    assert work_duration_hours(7200) == "2 小时"
    assert work_duration_hours(10800) == "3 小时"
    assert work_duration_hours(5400) == "1.5 小时"
    assert work_duration_hours(1800) == "30 分钟"
    assert work_duration_hours(0) == "0 分钟"
    assert work_duration_hours(30) == "1 分钟"


@pytest.mark.django_db
def test_guest_detail_forget_skill_uses_confirm_class_without_cancelled_equip_card_ui(manor_with_user):
    manor, client = manor_with_user
    guest_tpl = GuestTemplate.objects.create(
        key=f"ux_forget_guest_{manor.id}",
        name="确认测试门客",
        archetype=GuestArchetype.MILITARY,
        rarity=GuestRarity.BLUE,
    )
    guest = Guest.objects.create(manor=manor, template=guest_tpl, status=GuestStatus.IDLE)
    skill = Skill.objects.create(
        key=f"ux_forget_skill_{manor.id}",
        name="破军斩",
        description="测试技能",
        kind="active",
        rarity=GuestRarity.BLUE,
    )
    GuestSkill.objects.create(guest=guest, skill=skill)

    response = client.get(reverse("guests:detail", args=[guest.pk]))
    assert response.status_code == 200
    body = response.content.decode("utf-8")
    assert 'class="forget-skill-form"' in body
    assert 'data-skill-name="破军斩"' in body
    assert 'id="equip-modal"' in body
    assert '<select name="gear"' in body
    assert "ux-equip-card-list" not in body
    assert "忠诚提示：" not in body


@pytest.mark.django_db
def test_task_board_exposes_mission_travel_preview_and_guest_agility_without_presets(manor_with_user):
    manor, client = manor_with_user
    guest_tpl = GuestTemplate.objects.create(
        key=f"ux_task_guest_{manor.id}",
        name="疾行门客",
        archetype=GuestArchetype.MILITARY,
        rarity=GuestRarity.GREEN,
    )
    guest = Guest.objects.create(manor=manor, template=guest_tpl, status=GuestStatus.IDLE, agility=120)
    mission = MissionTemplate.objects.create(
        key=f"ux_task_mission_{manor.id}",
        name="疾行测试任务",
        difficulty=MissionTemplate.Difficulty.JUNIOR,
        base_travel_time=600,
        daily_limit=3,
    )

    response = client.get(reverse("gameplay:tasks"), {"mission": mission.key})
    assert response.status_code == 200
    assert response.context["mission_base_travel_time"] == 600
    assert response.context["mission_march_time_multiplier"] == 1.0
    body = response.content.decode("utf-8")
    assert "js/pvp-travel.js" in body
    assert 'data-mission-base-time="600"' in body
    assert f'data-agility="{guest.agility}"' in body
    assert "data-task-travel-oneway" in body
    assert "data-task-travel-roundtrip" in body
    assert "满血" not in body
    assert "ux-guest-health-tag" not in body
    assert 'data-healthy="1"' in body
    assert "data-task-preset-load" not in body
    assert "防坑提示：" not in body

    expected_seconds = calculate_travel_time(600, [guest], {}, {})
    assert expected_seconds == int(600 * (1 - 120 / 1000))


@pytest.mark.django_db
def test_work_page_summary_and_claim_all_completed_rewards(manor_with_user):
    manor, client = manor_with_user
    _create_work_chest_templates()
    manor.silver = 0
    manor.action_points = 888
    manor.save(update_fields=["silver", "action_points"])

    guest_tpl_a = GuestTemplate.objects.create(
        key=f"ux_work_guest_a_{manor.id}",
        name="甲门客",
        archetype=GuestArchetype.CIVIL,
        rarity=GuestRarity.GRAY,
    )
    guest_tpl_b = GuestTemplate.objects.create(
        key=f"ux_work_guest_b_{manor.id}",
        name="乙门客",
        archetype=GuestArchetype.CIVIL,
        rarity=GuestRarity.GRAY,
    )
    guest_tpl_c = GuestTemplate.objects.create(
        key=f"ux_work_guest_c_{manor.id}",
        name="丙门客",
        archetype=GuestArchetype.CIVIL,
        rarity=GuestRarity.GRAY,
    )
    guest_a = Guest.objects.create(manor=manor, template=guest_tpl_a, status=GuestStatus.IDLE)
    guest_b = Guest.objects.create(manor=manor, template=guest_tpl_b, status=GuestStatus.IDLE)
    guest_c = Guest.objects.create(manor=manor, template=guest_tpl_c, status=GuestStatus.WORKING)

    work_1 = WorkTemplate.objects.create(
        key=f"ux_work_1_{manor.id}",
        name="书肆抄书",
        tier=WorkTemplate.Tier.JUNIOR,
        reward_silver=120,
        work_duration=7200,
        display_order=1,
    )
    work_2 = WorkTemplate.objects.create(
        key=f"ux_work_2_{manor.id}",
        name="酒楼跑堂",
        tier=WorkTemplate.Tier.JUNIOR,
        reward_silver=180,
        work_duration=5400,
        display_order=2,
    )
    work_3 = WorkTemplate.objects.create(
        key=f"ux_work_3_{manor.id}",
        name="茶馆说书",
        tier=WorkTemplate.Tier.JUNIOR,
        reward_silver=200,
        work_duration=3600,
        display_order=3,
    )

    now = timezone.now()
    done_1 = WorkAssignment.objects.create(
        manor=manor,
        guest=guest_a,
        work_template=work_1,
        status=WorkAssignment.Status.COMPLETED,
        complete_at=now - timezone.timedelta(minutes=5),
        finished_at=now - timezone.timedelta(minutes=5),
    )
    done_2 = WorkAssignment.objects.create(
        manor=manor,
        guest=guest_b,
        work_template=work_2,
        status=WorkAssignment.Status.COMPLETED,
        complete_at=now - timezone.timedelta(minutes=1),
        finished_at=now - timezone.timedelta(minutes=1),
    )
    working = WorkAssignment.objects.create(
        manor=manor,
        guest=guest_c,
        work_template=work_3,
        status=WorkAssignment.Status.WORKING,
        complete_at=now + timezone.timedelta(minutes=30),
    )

    page = client.get(reverse("gameplay:work"))
    assert page.status_code == 200
    body = page.content.decode("utf-8")
    assert "打工名额 1/3" in body
    assert "当前行动力 888/1000" in body
    assert "2 小时" in body
    assert "1.5 小时" in body
    assert "一键领取全部（2）" in body

    claim_resp = client.post(reverse("gameplay:claim_all_work_rewards"), {"next": reverse("gameplay:work")})
    assert claim_resp.status_code == 302

    done_1.refresh_from_db()
    done_2.refresh_from_db()
    working.refresh_from_db()
    manor.refresh_from_db()
    assert done_1.reward_claimed is True
    assert done_2.reward_claimed is True
    assert working.reward_claimed is False
    assert working.status == WorkAssignment.Status.WORKING
    assert manor.silver == 300

    # 再次一键领取应安全幂等（不重复发放）
    second_resp = client.post(reverse("gameplay:claim_all_work_rewards"), {"next": reverse("gameplay:work")})
    assert second_resp.status_code == 302
    manor.refresh_from_db()
    assert manor.silver == 300


@pytest.mark.django_db
def test_raid_config_renders_agility_and_cross_region_badge_without_presets(manor_with_user, django_user_model):
    from gameplay.services.manor.core import ensure_manor

    manor, client = manor_with_user
    manor.region = "qi"
    manor.coordinate_x = 10
    manor.coordinate_y = 10
    manor.newbie_protection_until = None
    manor.save(update_fields=["region", "coordinate_x", "coordinate_y", "newbie_protection_until"])

    other_user = django_user_model.objects.create_user(username="ux_raid_target", password="pass123")
    target = ensure_manor(other_user)
    target.region = "chu"
    target.coordinate_x = 20
    target.coordinate_y = 20
    target.newbie_protection_until = None
    target.defeat_protection_until = None
    target.save(
        update_fields=[
            "region",
            "coordinate_x",
            "coordinate_y",
            "newbie_protection_until",
            "defeat_protection_until",
        ]
    )

    guest_tpl = GuestTemplate.objects.create(
        key=f"ux_raid_guest_{manor.id}",
        name="跨洲门客",
        archetype=GuestArchetype.MILITARY,
        rarity=GuestRarity.BLUE,
    )
    Guest.objects.create(manor=manor, template=guest_tpl, status=GuestStatus.IDLE, agility=240)

    resp = client.get(reverse("gameplay:raid_config", args=[target.pk]))
    assert resp.status_code == 200
    body = resp.content.decode("utf-8")
    assert "敏捷 240" in body
    assert "跨洲 ×1.5" in body
    assert "data-raid-preset-load" not in body
    assert "防坑提示：" not in body


@pytest.mark.django_db
def test_troop_recruitment_template_shows_hm_duration_and_max_button():
    from django.template.loader import render_to_string

    context = {
        "training_level": 1,
        "citang_level": 1,
        "manor_troop_used": 0,
        "manor_troop_capacity": 1000,
        "troop_bank_used": 0,
        "troop_bank_capacity": 1000,
        "speed_bonus_percent": 0,
        "can_recruit": True,
        "is_recruiting": False,
        "current_category": "all",
        "recruitment_categories": [],
        "active_recruitments": [],
        "manor": type("M", (), {"retainer_count": 50})(),
        "recruitment_page_obj": [
            {
                "key": "dao_bing",
                "name": "刀兵",
                "is_unlocked": True,
                "capacity_satisfied": True,
                "retainer_satisfied": True,
                "retainer_cost": 1,
                "equipment": [],
                "base_duration": 3660,
                "actual_duration": 1800,
                "max_quantity": 25,
                "can_afford": True,
                "owned_count": 0,
            }
        ],
    }
    html = render_to_string("gameplay/troop_recruitment.html", context)
    assert "1小时1分钟" in html
    assert "0小时30分钟" in html
    assert 'data-duration-format="hm"' in html
    assert 'data-quantity-max-target="quantity-dao_bing"' in html
    assert 'data-max-quantity="25"' in html
    assert ">最大</button>" in html


def test_cancelled_equipment_view_helper_signature_unchanged():
    # sanity check that gear_options_view still exists with original RequestFactory compatibility
    from guests.views.equipment import _gear_options_for_guest

    assert callable(_gear_options_for_guest)
    assert callable(get_gear_template_set_info_map)
    assert RequestFactory().get("/") is not None
