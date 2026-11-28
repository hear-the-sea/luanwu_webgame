from __future__ import annotations

import uuid

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from gameplay.models import ItemTemplate, Message, RaidRun
from gameplay.services.manor.core import ensure_manor
from guests.models import Guest, GuestTemplate, Skill, SkillBook
from tests.battle_report_view.support import create_report


@pytest.mark.django_db
def test_raid_report_without_run_relation_uses_defender_perspective_from_message(client, django_user_model):
    attacker_user = django_user_model.objects.create_user(
        username="raid_report_attacker_msg",
        password="pass123",
        email="raid_report_attacker_msg@test.local",
    )
    defender_user = django_user_model.objects.create_user(
        username="raid_report_defender_msg",
        password="pass123",
        email="raid_report_defender_msg@test.local",
    )
    attacker_manor = ensure_manor(attacker_user)
    defender_manor = ensure_manor(defender_user)

    report = create_report(
        manor=attacker_manor,
        opponent_name=defender_manor.display_name,
        battle_type="raid",
        seed=3,
        attacker_equipment_bonuses=[
            {
                "template_key": "equip_jiguanchuniao",
                "name": "机关雏鸟",
                "equipped_count": 1,
                "effective_count": 1,
                "capped": False,
                "bonuses": {"gong": {"attack": {"flat": 0, "pct": 0.01}}},
            }
        ],
        defender_equipment_bonuses=[
            {
                "template_key": "equip_jixiemao",
                "name": "机械猫",
                "equipped_count": 1,
                "effective_count": 1,
                "capped": False,
                "bonuses": {"gong": {"hp": {"flat": 0, "pct": 0.01}}},
            }
        ],
    )
    report.losses = {
        "attacker": {"troops_lost": 2, "casualties": [{"label": "进攻方护院", "lost": 2}]},
        "defender": {"troops_lost": 1, "casualties": [{"label": "防守方护院", "lost": 1}]},
    }
    report.save(update_fields=["losses"])
    Message.objects.create(
        manor=defender_manor,
        kind=Message.Kind.BATTLE,
        title="踢馆战报 - 防守失败",
        battle_report=report,
    )

    assert client.login(username="raid_report_defender_msg", password="pass123")
    response = client.get(reverse("battle:report_detail", kwargs={"pk": report.pk}))

    assert response.status_code == 200
    assert response.context["player_side"] == "defender"
    assert response.context["my_side"] == "defender"
    assert response.context["left_side"] == "defender"
    assert response.context["right_side"] == "attacker"
    assert response.context["attacker_team_display"][0]["name"] == "D"
    assert response.context["defender_team_display"][0]["name"] == "A"
    assert response.context["attacker_equipment_bonuses"][0]["name"] == "机械猫"
    assert response.context["defender_equipment_bonuses"][0]["name"] == "机关雏鸟"
    assert response.context["equipment_left_title"] == "我方"
    assert response.context["equipment_right_title"] == "敌方"
    assert response.context["equipment_left_bonuses"][0]["name"] == "机械猫"
    assert response.context["equipment_right_bonuses"][0]["name"] == "机关雏鸟"
    assert response.context["round_left_title"] == "我方（防守方）"
    assert response.context["round_right_title"] == "敌方（进攻方）"
    assert response.context["left_loss_title"] == "我方损失"
    assert response.context["right_loss_title"] == "敌方损失"
    assert response.context["loss_left"]["casualties"][0]["label"] == "防守方护院"
    assert response.context["loss_right"]["casualties"][0]["label"] == "进攻方护院"
    assert response.context["report_title"] == "踢馆战报 - 防守失败"
    assert response.context["report_matchup"] == {
        "attacker_name": attacker_manor.display_name,
        "defender_name": defender_manor.display_name,
    }
    assert response.context["report_matchup_display"] == {
        "left_label": "我方（防守方）",
        "left_name": defender_manor.display_name,
        "right_label": "敌方（进攻方）",
        "right_name": attacker_manor.display_name,
    }
    body = response.content.decode("utf-8")
    assert 'aria-label="踢馆对战双方"' in body
    matchup_html = body.split('<div class="battle-report-matchup"', 1)[1].split("</div>\n        </div>", 1)[0]
    assert matchup_html.index("我方（防守方）") < matchup_html.index("敌方（进攻方）")
    assert matchup_html.index(f"<strong>{defender_manor.display_name}</strong>") < matchup_html.index(
        f"<strong>{attacker_manor.display_name}</strong>"
    )
    overview_html = body.split('<section class="battle-overview-table"', 1)[1].split("</section>", 1)[0]
    assert overview_html.index("我方") < overview_html.index("敌方")
    assert overview_html.index("机械猫") < overview_html.index("机关雏鸟")
    settlement_html = body.split('<div class="battle-settlement-table"', 1)[1].split("</section>", 1)[0]
    assert settlement_html.index("我方损失") < settlement_html.index("敌方损失")
    assert settlement_html.index("防守方护院 × 1") < settlement_html.index("进攻方护院 × 2")


@pytest.mark.django_db
def test_defense_mission_report_without_run_relation_infers_defender_by_guest_ownership(client, django_user_model):
    user = django_user_model.objects.create_user(
        username="mission_report_defense_owner",
        password="pass123",
        email="mission_report_defense_owner@test.local",
    )
    manor = ensure_manor(user)

    template = GuestTemplate.objects.create(
        key=f"battle_view_guest_{uuid.uuid4().hex[:10]}",
        name="守将",
        archetype="military",
        rarity="blue",
        base_attack=100,
        base_intellect=80,
        base_defense=100,
        base_agility=80,
        base_luck=50,
        base_hp=1000,
    )
    my_guest = Guest.objects.create(manor=manor, template=template, level=10)

    report = create_report(
        manor=manor,
        opponent_name="防守任务",
        battle_type="task1",
        attacker_team=[{"name": "敌将", "guest_id": None, "template_key": "enemy"}],
        defender_team=[{"name": my_guest.display_name, "guest_id": my_guest.id, "template_key": template.key}],
        winner="defender",
        seed=11,
    )

    assert client.login(username="mission_report_defense_owner", password="pass123")
    response = client.get(reverse("battle:report_detail", kwargs={"pk": report.pk}))

    assert response.status_code == 200
    assert response.context["player_side"] == "defender"
    assert response.context["my_side"] == "defender"
    assert response.context["attacker_team_display"][0]["name"] == my_guest.display_name
    assert response.context["defender_team_display"][0]["name"] == "敌将"


@pytest.mark.django_db
def test_raid_defender_failure_shows_pvp_loss_items(client, django_user_model):
    attacker_user = django_user_model.objects.create_user(
        username="raid_report_attacker",
        password="pass123",
        email="raid_report_attacker@test.local",
    )
    defender_user = django_user_model.objects.create_user(
        username="raid_report_defender",
        password="pass123",
        email="raid_report_defender@test.local",
    )
    attacker_manor = ensure_manor(attacker_user)
    defender_manor = ensure_manor(defender_user)

    report = create_report(manor=attacker_manor, opponent_name=defender_manor.display_name, battle_type="raid", seed=7)
    RaidRun.objects.create(
        attacker=attacker_manor,
        defender=defender_manor,
        battle_report=report,
        status=RaidRun.Status.RETURNING,
        loot_resources={"silver": 321, "grain": 123},
        loot_items={"mysterious_stone": 2},
        battle_rewards={"capture": {"guest_name": "赵云", "from": "defender"}},
        is_attacker_victory=True,
    )
    Message.objects.create(
        manor=defender_manor,
        kind=Message.Kind.BATTLE,
        title="踢馆战报 - 防守失败",
        battle_report=report,
    )

    assert client.login(username="raid_report_defender", password="pass123")
    response = client.get(reverse("battle:report_detail", kwargs={"pk": report.pk}))
    body = response.content.decode("utf-8")

    assert response.status_code == 200
    assert response.context["report_matchup"] == {
        "attacker_name": attacker_manor.display_name,
        "defender_name": defender_manor.display_name,
    }
    assert response.context["report_matchup_display"] == {
        "left_label": "我方（防守方）",
        "left_name": defender_manor.display_name,
        "right_label": "敌方（进攻方）",
        "right_name": attacker_manor.display_name,
    }
    assert 'aria-label="踢馆对战双方"' in body
    assert "战斗损失" in body
    assert "银两 -321" in body
    assert "粮食 -123" in body
    assert "未知奖励 -2" in body
    assert "mysterious_stone" not in body
    assert "门客被俘（赵云）" in body
    assert "战斗失败不获得奖励" not in body

    client.force_login(attacker_user)
    attacker_response = client.get(reverse("battle:report_detail", kwargs={"pk": report.pk}))
    assert attacker_response.context["report_matchup"] == response.context["report_matchup"]
    assert attacker_response.context["report_matchup_display"] == {
        "left_label": "我方（进攻方）",
        "left_name": attacker_manor.display_name,
        "right_label": "敌方（防守方）",
        "right_name": defender_manor.display_name,
    }


@pytest.mark.django_db
def test_raid_report_reuses_label_queries_for_loss_items(client, django_user_model):
    attacker_user = django_user_model.objects.create_user(
        username="raid_report_query_attacker",
        password="pass123",
        email="raid_report_query_attacker@test.local",
    )
    defender_user = django_user_model.objects.create_user(
        username="raid_report_query_defender",
        password="pass123",
        email="raid_report_query_defender@test.local",
    )
    attacker_manor = ensure_manor(attacker_user)
    defender_manor = ensure_manor(defender_user)

    ItemTemplate.objects.create(
        key="battle_view_mysterious_stone",
        name="神秘石",
        effect_type=ItemTemplate.EffectType.TOOL,
    )
    skill = Skill.objects.create(key="battle_view_skill_alpha", name="技能A")
    SkillBook.objects.create(key="battle_view_skill_book", name="战报技能书", skill=skill)

    report = create_report(manor=attacker_manor, opponent_name=defender_manor.display_name, battle_type="raid", seed=17)
    RaidRun.objects.create(
        attacker=attacker_manor,
        defender=defender_manor,
        battle_report=report,
        status=RaidRun.Status.RETURNING,
        loot_resources={"silver": 321},
        loot_items={
            "battle_view_mysterious_stone": 2,
            "battle_view_skill_book": 1,
        },
        is_attacker_victory=True,
    )
    Message.objects.create(
        manor=defender_manor,
        kind=Message.Kind.BATTLE,
        title="踢馆战报 - 查询优化",
        battle_report=report,
    )

    assert client.login(username="raid_report_query_defender", password="pass123")
    with CaptureQueriesContext(connection) as captured:
        response = client.get(reverse("battle:report_detail", kwargs={"pk": report.pk}))
        body = response.content.decode("utf-8")

    item_template_queries = [
        query for query in captured.captured_queries if 'from "gameplay_itemtemplate"' in query["sql"].lower()
    ]
    skill_book_queries = [
        query for query in captured.captured_queries if 'from "guests_skillbook"' in query["sql"].lower()
    ]

    assert response.status_code == 200
    assert "神秘石 -2" in body
    assert "战报技能书 -1" in body
    assert len(item_template_queries) == 1
    assert len(skill_book_queries) == 1
