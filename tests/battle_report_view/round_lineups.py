from __future__ import annotations

import pytest
from django.urls import reverse

from gameplay.services.manor.core import ensure_manor
from tests.battle_report_view.support import create_report


@pytest.mark.django_db
def test_report_round_renders_starting_lineups_in_fixed_attacker_defender_columns(
    client,
    django_user_model,
    monkeypatch,
):
    user = django_user_model.objects.create_user(username="round_lineup_report", password="pass123")
    manor = ensure_manor(user)
    report = create_report(
        manor=manor,
        opponent_name="演武对手",
        battle_type="task1",
        rounds=[
            {
                "round": 2,
                "lineups": {
                    "attacker": {
                        "guests": [
                            {
                                "name": "进攻慢门客",
                                "template_key": "attacker_round_guest",
                                "agility": 80,
                                "current_hp": 900,
                                "max_hp": 1000,
                            },
                            {
                                "name": "进攻快门客",
                                "template_key": "attacker_fast_round_guest",
                                "agility": 180,
                                "current_hp": 850,
                                "max_hp": 1000,
                            },
                        ],
                        "city_defenses": [
                            {
                                "key": "wall",
                                "name": "城墙",
                                "level": 8,
                                "hp": 24000,
                                "max_hp": 24000,
                            }
                        ],
                        "troops": [
                            {"name": "刀圣", "template_key": "dao_sheng", "count": 500},
                            {"name": "剑圣", "template_key": "jian_sheng", "count": 450},
                        ],
                    },
                    "defender": {
                        "guests": [
                            {
                                "name": "防守慢门客",
                                "template_key": "defender_round_guest",
                                "agility": 90,
                                "current_hp": 700,
                                "max_hp": 1000,
                            },
                            {
                                "name": "防守快门客",
                                "template_key": "defender_fast_round_guest",
                                "agility": 210,
                                "current_hp": 650,
                                "max_hp": 1000,
                            },
                        ],
                        "troops": [],
                    },
                },
                "events": [
                    {
                        "side": "attacker",
                        "order": 1,
                        "actor": "进攻慢门客",
                        "status": "charging",
                        "message": "蓄势待发",
                    },
                    {
                        "side": "defender",
                        "order": 2,
                        "actor": "防守慢门客",
                        "status": "charging",
                        "message": "严阵以待",
                    },
                ],
            }
        ],
    )
    monkeypatch.setattr(
        "battle.views.load_avatar_map",
        lambda _keys: {
            "attacker_round_guest": "/media/guests/attacker.webp",
            "attacker_fast_round_guest": "/media/guests/attacker-fast.webp",
            "defender_round_guest": "/media/guests/defender.webp",
            "defender_fast_round_guest": "/media/guests/defender-fast.webp",
        },
    )

    assert client.login(username="round_lineup_report", password="pass123")
    response = client.get(reverse("battle:report_detail", kwargs={"pk": report.pk}))

    assert response.status_code == 200
    battle_round = response.context["battle_rounds"][0]
    assert [event["actor"] for event in battle_round["attacker_events"]] == ["进攻慢门客"]
    assert [event["actor"] for event in battle_round["defender_events"]] == ["防守慢门客"]

    body = response.content.decode("utf-8")
    assert '<section class="dashboard battle-report-page">' in body
    round_html = body[
        body.index('data-battle-round="2"') : body.index("</article>", body.index('data-battle-round="2"'))
    ]
    assert round_html.index("第 2 回合") < round_html.index("我方（进攻方）")
    assert round_html.index("我方（进攻方）") < round_html.index("敌方（防守方）")
    assert round_html.index("我方（进攻方）") < round_html.index('aria-label="我方（进攻方）剩余门客"')
    assert round_html.index('aria-label="我方（进攻方）剩余门客"') < round_html.index(
        'aria-label="我方（进攻方）剩余护院"'
    )
    assert round_html.index('aria-label="我方（进攻方）剩余护院"') < round_html.index(
        'aria-label="我方（进攻方）行动记录"'
    )
    assert 'src="/media/guests/attacker.webp" alt="进攻慢门客"' in round_html
    assert 'src="/media/guests/attacker-fast.webp" alt="进攻快门客"' in round_html
    assert 'src="/media/guests/defender.webp" alt="防守慢门客"' in round_html
    assert 'src="/media/guests/defender-fast.webp" alt="防守快门客"' in round_html
    assert round_html.index('alt="进攻快门客"') < round_html.index('alt="进攻慢门客"')
    assert round_html.index('alt="防守快门客"') < round_html.index('alt="防守慢门客"')
    assert round_html.index("崭新的高级城墙") < round_html.index("刀圣</span>:<strong>500</strong>")
    assert "刀圣</span>:<strong>500</strong>" in round_html
    assert "剑圣</span>:<strong>450</strong>" in round_html
    assert "被歼灭" in round_html
    assert "蓄势待发" in round_html
    assert "严阵以待" in round_html
    assert "回合开始阵容" not in round_html
    assert "具体行动" not in round_html
    assert "旧战报未记录回合阵容" not in round_html


@pytest.mark.django_db
def test_defense_mission_and_raid_defender_put_viewer_on_left_across_all_sections(
    client,
    django_user_model,
):
    from gameplay.models import Message, MissionRun, MissionTemplate, RaidRun

    attacker_user = django_user_model.objects.create_user(username="left_col_attacker", password="pass123")
    defender_user = django_user_model.objects.create_user(username="left_col_defender", password="pass123")
    attacker_manor = ensure_manor(attacker_user)
    defender_manor = ensure_manor(defender_user)

    shared_rounds = [
        {
            "round": 1,
            "lineups": {
                "attacker": {
                    "guests": [{"name": "来袭敌将", "template_key": "enemy_atk", "agility": 120}],
                    "city_defenses": [],
                    "troops": [{"name": "刀圣", "template_key": "dao_sheng", "count": 300}],
                },
                "defender": {
                    "guests": [{"name": "我方守将", "template_key": "ally_def", "agility": 150}],
                    "city_defenses": [
                        {"key": "wall", "name": "城墙", "level": 8, "hp": 24000, "max_hp": 24000},
                    ],
                    "troops": [{"name": "箭神", "template_key": "arrow_god", "count": 200}],
                },
            },
            "events": [
                {
                    "side": "attacker",
                    "order": 1,
                    "actor": "来袭敌将",
                    "status": "charging",
                    "message": "敌军强攻",
                    "actor_state": {"side": "attacker", "percent": 90, "status": "healthy"},
                },
                {
                    "side": "defender",
                    "order": 2,
                    "actor": "我方守将",
                    "status": "charging",
                    "message": "据城反击",
                    "actor_state": {"side": "defender", "percent": 80, "status": "healthy"},
                },
            ],
        }
    ]
    shared_equipment = {
        "attacker_equipment_bonuses": [
            {
                "template_key": "equip_jiguanchuniao",
                "name": "进攻机关",
                "equipped_count": 1,
                "effective_count": 1,
                "bonuses": {"gong": {"attack": {"flat": 0, "pct": 0.01}}},
            }
        ],
        "defender_equipment_bonuses": [
            {
                "template_key": "equip_jixiemao",
                "name": "防守机关",
                "equipped_count": 1,
                "effective_count": 1,
                "bonuses": {"gong": {"hp": {"flat": 0, "pct": 0.01}}},
            }
        ],
    }
    shared_losses = {
        "attacker": {"troops_lost": 12, "casualties": [{"label": "刀圣", "lost": 12}]},
        "defender": {"troops_lost": 4, "casualties": [{"label": "箭神", "lost": 4}]},
    }

    # 1) 防守任务战报：玩家为防守方，整页均在左侧
    defense_mission = MissionTemplate.objects.create(
        key="defense_left_column_case",
        name="守城演练",
        is_defense=True,
    )
    defense_report = create_report(
        manor=defender_manor,
        opponent_name=defense_mission.name,
        battle_type="task1",
        winner="defender",
        rounds=shared_rounds,
        **shared_equipment,
    )
    defense_report.losses = shared_losses
    defense_report.save(update_fields=["losses"])
    MissionRun.objects.create(
        manor=defender_manor,
        mission=defense_mission,
        status=MissionRun.Status.COMPLETED,
        battle_report=defense_report,
    )

    assert client.login(username="left_col_defender", password="pass123")
    defense_resp = client.get(reverse("battle:report_detail", kwargs={"pk": defense_report.pk}))
    assert defense_resp.status_code == 200
    assert defense_resp.context["left_side"] == "defender"
    assert defense_resp.context["right_side"] == "attacker"
    defense_body = defense_resp.content.decode("utf-8")

    overview_html = defense_body.split('<section class="battle-overview-table"', 1)[1].split("</section>", 1)[0]
    assert overview_html.index("我方") < overview_html.index("敌方")
    assert overview_html.index("防守机关") < overview_html.index("进攻机关")

    round_html = defense_body[
        defense_body.index('data-battle-round="1"') : defense_body.index(
            "</article>", defense_body.index('data-battle-round="1"')
        )
    ]
    assert round_html.index("我方（防守方）") < round_html.index("敌方（进攻方）")
    assert round_html.index('aria-label="我方（防守方）剩余门客"') < round_html.index(
        'aria-label="敌方（进攻方）剩余门客"'
    )
    assert round_html.index("我方守将") < round_html.index("来袭敌将")
    assert round_html.index("崭新的高级城墙") < round_html.index("刀圣</span>:<strong>300</strong>")
    assert round_html.index("箭神</span>:<strong>200</strong>") < round_html.index("刀圣</span>:<strong>300</strong>")
    assert round_html.index("据城反击") < round_html.index("敌军强攻")

    settlement_html = defense_body.split('<div class="battle-settlement-table"', 1)[1].split("</section>", 1)[0]
    assert settlement_html.index("我方损失") < settlement_html.index("敌方损失")
    assert settlement_html.index("箭神 × 4") < settlement_html.index("刀圣 × 12")

    # 2) 踢馆战报：攻守双方看同一份战报，各自都在左侧
    raid_report = create_report(
        manor=attacker_manor,
        opponent_name=defender_manor.display_name,
        battle_type="raid",
        winner="attacker",
        rounds=shared_rounds,
        **shared_equipment,
    )
    raid_report.losses = shared_losses
    raid_report.save(update_fields=["losses"])
    RaidRun.objects.create(
        attacker=attacker_manor,
        defender=defender_manor,
        battle_report=raid_report,
        status=RaidRun.Status.RETURNING,
        is_attacker_victory=True,
    )
    Message.objects.create(
        manor=defender_manor,
        kind=Message.Kind.BATTLE,
        title="踢馆战报 - 防守失败",
        battle_report=raid_report,
    )

    raid_def_resp = client.get(reverse("battle:report_detail", kwargs={"pk": raid_report.pk}))
    assert raid_def_resp.status_code == 200
    raid_def_body = raid_def_resp.content.decode("utf-8")
    raid_def_round = raid_def_body[
        raid_def_body.index('data-battle-round="1"') : raid_def_body.index(
            "</article>", raid_def_body.index('data-battle-round="1"')
        )
    ]
    assert raid_def_round.index("我方（防守方）") < raid_def_round.index("敌方（进攻方）")
    assert raid_def_round.index("据城反击") < raid_def_round.index("敌军强攻")
    assert raid_def_body.index(f"<strong>{defender_manor.display_name}</strong>") < raid_def_body.index(
        f"<strong>{attacker_manor.display_name}</strong>"
    )

    client.force_login(attacker_user)
    raid_atk_resp = client.get(reverse("battle:report_detail", kwargs={"pk": raid_report.pk}))
    assert raid_atk_resp.status_code == 200
    raid_atk_body = raid_atk_resp.content.decode("utf-8")
    raid_atk_round = raid_atk_body[
        raid_atk_body.index('data-battle-round="1"') : raid_atk_body.index(
            "</article>", raid_atk_body.index('data-battle-round="1"')
        )
    ]
    assert raid_atk_round.index("我方（进攻方）") < raid_atk_round.index("敌方（防守方）")
    assert raid_atk_round.index("敌军强攻") < raid_atk_round.index("据城反击")
    assert raid_atk_body.index(f"<strong>{attacker_manor.display_name}</strong>") < raid_atk_body.index(
        f"<strong>{defender_manor.display_name}</strong>"
    )


@pytest.mark.django_db
def test_report_round_marks_missing_historical_lineup_snapshot(client, django_user_model):
    user = django_user_model.objects.create_user(username="legacy_round_lineup_report", password="pass123")
    manor = ensure_manor(user)
    report = create_report(
        manor=manor,
        opponent_name="旧战报对手",
        battle_type="task1",
        rounds=[{"round": 1, "events": []}],
    )

    assert client.login(username="legacy_round_lineup_report", password="pass123")
    response = client.get(reverse("battle:report_detail", kwargs={"pk": report.pk}))

    assert response.status_code == 200
    assert response.context["battle_rounds"][0]["has_lineup_snapshot"] is False
    assert "旧战报未记录回合阵容" in response.content.decode("utf-8")


@pytest.mark.django_db
def test_report_uses_reserved_equipment_and_settlement_tables_without_lineup_comparison(client, django_user_model):
    user = django_user_model.objects.create_user(username="flat_report_tables", password="pass123")
    manor = ensure_manor(user)
    report = create_report(
        manor=manor,
        opponent_name="演武对手",
        battle_type="task1",
        attacker_team=[
            {
                "name": "赵云",
                "guest_id": 31,
                "template_key": "zhao_yun",
            }
        ],
        defender_team=[{"name": "守将", "guest_id": 32, "template_key": "defender"}],
    )
    report.losses = {
        "attacker": {
            "troops_lost": 5,
            "casualties": [{"label": "刀圣", "lost": 5}],
        },
        "defender": {
            "troops_lost": 3,
            "casualties": [{"label": "剑圣", "lost": 3}],
        },
    }
    report.drops = {"silver": 88}
    report.save(update_fields=["losses", "drops"])

    assert client.login(username="flat_report_tables", password="pass123")
    response = client.get(reverse("battle:report_detail", kwargs={"pk": report.pk}))

    assert response.status_code == 200
    body = response.content.decode("utf-8")
    assert '<div class="tw-section-header battle-report-title">' in body
    assert "<h1>= 演武对手 战报 =</h1>" in body
    assert "阵容对比" not in body
    assert 'class="battle-overview-table"' in body
    assert body.count('<span class="battle-table-label">装备属性加成</span>') == 2
    assert body.count('<span class="battle-table-empty">无</span>') == 2
    assert response.context["attacker_equipment_bonuses"] == []
    assert response.context["defender_equipment_bonuses"] == []
    assert 'class="battle-settlement-table"' in body
    assert "刀圣 × 5" in body
    assert "剑圣 × 3" in body
    assert ">5</strong>" not in body
    assert ">3</strong>" not in body
    assert "银两 +88" in body


@pytest.mark.django_db
def test_report_renders_guest_only_casualties_as_units(client, django_user_model):
    user = django_user_model.objects.create_user(username="guest_only_casualties", password="pass123")
    manor = ensure_manor(user)
    report = create_report(
        manor=manor,
        opponent_name="门客演武对手",
        battle_type="task1",
    )
    report.losses = {
        "attacker": {
            "troops_lost": 0,
            "casualties": [
                {"key": "attacker_guest", "label": "阵亡门客甲", "lost": 1},
                {"key": "zero_loss_troop", "label": "不应显示的零损失单位", "lost": 0},
                {"key": "invalid_loss", "label": "不应显示的非法损失", "lost": "invalid"},
            ],
        },
        "defender": {
            "troops_lost": 0,
            "casualties": [{"key": "defender_guest", "label": "阵亡门客乙", "lost": "2"}],
        },
    }
    report.save(update_fields=["losses"])

    assert client.login(username="guest_only_casualties", password="pass123")
    response = client.get(reverse("battle:report_detail", kwargs={"pk": report.pk}))

    assert response.status_code == 200
    assert response.context["loss_left_casualties"] == [{"label": "阵亡门客甲", "lost": 1}]
    assert response.context["loss_right_casualties"] == [{"label": "阵亡门客乙", "lost": 2}]

    settlement_html = response.content.decode("utf-8").split('<div class="battle-settlement-table"', 1)[1]
    assert settlement_html.count("阵亡单位") == 2
    assert "阵亡门客甲 × 1" in settlement_html
    assert "阵亡门客乙 × 2" in settlement_html
    assert "不应显示的零损失单位" not in settlement_html
    assert "不应显示的非法损失" not in settlement_html


@pytest.mark.django_db
def test_report_renders_persisted_troop_device_bonuses_and_five_copy_cap(client, django_user_model):
    user = django_user_model.objects.create_user(username="device_bonus_report", password="pass123")
    manor = ensure_manor(user)
    report = create_report(
        manor=manor,
        opponent_name="器械演武",
        battle_type="task1",
        attacker_equipment_bonuses=[
            {
                "template_key": "equip_jixiemao",
                "name": "机械猫",
                "equipped_count": 7,
                "effective_count": 5,
                "capped": True,
                "bonuses": {"gong": {"hp": {"flat": 0, "pct": 0.05}}},
            }
        ],
        defender_equipment_bonuses=[
            {
                "template_key": "equip_xuanwujigui",
                "name": "玄武机龟",
                "equipped_count": 2,
                "effective_count": 2,
                "capped": False,
                "bonuses": {
                    "qiang": {
                        "attack": {"flat": 0, "pct": 0.01},
                        "defense": {"flat": 0, "pct": 0.01},
                        "hp": {"flat": 0, "pct": 0.01},
                    }
                },
            }
        ],
    )

    assert client.login(username="device_bonus_report", password="pass123")
    response = client.get(reverse("battle:report_detail", kwargs={"pk": report.pk}))

    assert response.status_code == 200
    body = response.content.decode("utf-8")
    assert "机械猫 × 5" in body
    assert "弓系生命 +5%" in body
    assert "已装备 7 件，仅前 5 件生效" in body
    assert "玄武机龟 × 2" in body
    assert "枪系全部属性 +1%" in body
