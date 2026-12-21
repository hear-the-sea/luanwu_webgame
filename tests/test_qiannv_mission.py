"""抢亲生命周期、进度去重、任务入口与奇遇。"""

from types import SimpleNamespace

import pytest
from django.urls import reverse
from django.utils import timezone

from battle.models import BattleReport
from core.exceptions import MissionGuestSelectionError
from gameplay.models import MissionRun, MissionTemplate, QiannvProgress
from gameplay.services import qiannv
from gameplay.services.missions_impl import execution, mission_followups
from gameplay.services.missions_impl.attempts import bulk_mission_attempts_today, mission_attempts_today
from gameplay.services.qixi_magpie import record_qixi_magpie_progress_from_report
from guests.models import GuestTemplate, Skill
from guests.services.recruitment_guests import create_guest_from_template

pytestmark = pytest.mark.django_db


@pytest.fixture
def party(manor_with_user, game_data, mission_templates, monkeypatch):
    manor, client = manor_with_user
    mission = MissionTemplate.objects.get(key=qiannv.MISSION_KEY)
    ning = create_guest_from_template(manor=manor, template=GuestTemplate.objects.get(key="orig_ning_caichen"))
    ning.skills.add(Skill.objects.get(key="qn_tiandi"))
    progress = QiannvProgress.objects.create(manor=manor, energy=200, ning_obtained=True)
    monkeypatch.setattr(mission_followups, "try_prepare_launch_report", lambda *args, **kwargs: None)
    monkeypatch.setattr(mission_followups, "dispatch_complete_mission_task", lambda *args, **kwargs: None)
    return manor, client, mission, ning, progress


def _rounds(ning):
    return [
        {
            "events": [
                {
                    "actor_guest_id": ning.pk,
                    "actor_template_key": "orig_ning_caichen",
                    "skills": ["浩然正气"],
                    "side": "attacker",
                }
                for _ in range(5)
            ]
        }
    ]


def _report(run, ning, winner, hp):
    run.battle_report = BattleReport.objects.create(
        manor=run.manor,
        opponent_name="黑山",
        winner=winner,
        starts_at=timezone.now(),
        completed_at=timezone.now(),
        rounds=_rounds(ning),
        attacker_team=[
            {"guest_id": ning.pk, "remaining_hp": hp, "level": ning.level, "rarity": "blue", "max_hp": ning.max_hp}
        ],
        losses={"attacker": {"hp_updates": {str(ning.pk): hp}}},
        drops={},
    )
    run.save(update_fields=["battle_report"])


@pytest.mark.parametrize("roll,encounter", [(0.019, True), (0.02, False)])
def test_story_page_and_success(party, monkeypatch, roll, encounter):
    manor, client, mission, ning, progress = party
    progress.encounters = 99
    progress.save()
    page = client.get(reverse("gameplay:tasks"), {"mission": mission.key})
    assert page.status_code == 200
    assert "保底" not in page.content.decode() and "必遇" not in page.content.decode()
    assert b"data-rescue-button" in page.content and b"data-ning" in page.content
    response = client.post(
        reverse("gameplay:accept_mission"),
        {
            "mission_key": mission.key,
            "guest_ids": [ning.id],
            "rescue": "1",
        },
    )
    assert response.status_code == 302
    progress.refresh_from_db()
    run = progress.rescue_run
    assert run and progress.energy == 0
    assert qiannv.rescue_mission(mission).enemy_guests != mission.enemy_guests
    ning.skills.clear()
    _report(run, ning, "attacker", 1)
    monkeypatch.setattr(qiannv.random, "random", lambda: roll)
    assert execution.finalize_mission_run(run)
    assert not execution.finalize_mission_run(run)
    progress.refresh_from_db()
    assert progress.xiaoqian_obtained and progress.yan_obtained is encounter and not progress.rescue_run_id
    assert progress.energy == 0 and progress.encounters == 99
    assert "抢亲成功" in progress.last_event
    assert mission_attempts_today(manor, mission) == 1
    from gameplay.models import Message

    direct_mails = list(Message.objects.filter(manor=manor, kind=Message.Kind.REWARD).order_by("id"))
    expected_titles = ["兰若寺奇缘 · 聂小倩已入庄"] + (["兰若寺奇缘 · 燕赤霞已入庄"] if encounter else [])
    assert [mail.title for mail in direct_mails] == expected_titles
    assert all(not mail.has_attachments and not mail.is_deletion_protected for mail in direct_mails)


@pytest.mark.parametrize("winner,hp", [("attacker", 0), ("defender", 1), ("draw", 1)])
def test_failed_rescue(party, winner, hp, monkeypatch):
    manor, client, mission, ning, progress = party
    run = execution.launch_mission(manor, mission, [ning.pk], {}, rescue=True)
    _report(run, ning, winner, hp)
    monkeypatch.setattr(qiannv.random, "random", lambda: 0.9)
    execution.finalize_mission_run(run)
    progress.refresh_from_db()
    assert progress.energy == 0 and not progress.xiaoqian_obtained and not progress.rescue_run_id
    assert "抢亲失败" in progress.last_event


def test_energy_and_insufficient_rescue(party):
    manor, client, mission, ning, progress = party
    progress.energy = 0
    progress.save()
    with pytest.raises(MissionGuestSelectionError, match="正气不足"):
        execution.launch_mission(manor, mission, [ning.pk], {}, rescue=True)
    assert not MissionRun.objects.filter(manor=manor).exists()
    for _ in range(2):
        record_qixi_magpie_progress_from_report(
            SimpleNamespace(rounds=_rounds(ning)), source_key="arena:42", attacker_manor_id=manor.pk
        )
    run = execution.launch_mission(manor, mission, [ning.pk], {})
    _report(run, ning, "defender", 1)
    execution.finalize_mission_run(run)
    progress.refresh_from_db()
    assert progress.energy == 12
    assert not progress.encounters


@pytest.mark.parametrize("retreat", [True, False])
def test_rescue_retreat_and_fallback(party, retreat, monkeypatch):
    manor, client, mission, ning, progress = party
    run = execution.launch_mission(manor, mission, [ning.pk], {}, rescue=True)
    if retreat:
        run.is_retreating = True
        run.save(update_fields=["is_retreating"])
    else:

        def fail_report(**kwargs):
            assert any(g["key"] == "task_qn_judge" for g in kwargs["mission"].enemy_guests)
            raise MissionGuestSelectionError("模拟兜底战报失败")

        monkeypatch.setattr(execution, "generate_sync_battle_report", fail_report)
    execution.finalize_mission_run(run)
    progress.refresh_from_db()
    assert progress.energy == (0 if retreat else 200)
    assert not progress.rescue_run_id
    assert mission_attempts_today(manor, mission) == int(retreat)
    assert bulk_mission_attempts_today(manor, [mission])[mission.key] == int(retreat)


def test_story_prisoner_can_be_executed_or_recruited_and_reobtained(party, user_factory):
    import random

    from gameplay.models import InventoryItem, ItemTemplate, JailPrisoner
    from gameplay.services.jail import execute_prisoner, recruit_prisoner
    from gameplay.services.jail_persuasion.interactions import observe_prisoner
    from gameplay.services.manor.core import ensure_manor
    from gameplay.services.qiannv_rewards import grant_or_reserve

    manor, _, _, _, progress = party
    progress.xiaoqian_obtained = True
    progress.yan_obtained = True
    progress.save(update_fields=["xiaoqian_obtained", "yan_obtained"])

    captor = ensure_manor(user_factory())
    gold_tpl, _ = ItemTemplate.objects.get_or_create(key="gold_bar", defaults={"name": "金条"})
    InventoryItem.objects.create(manor=captor, template=gold_tpl, quantity=200)

    xiaoqian_tpl = GuestTemplate.objects.get(key="orig_nie_xiaoqian")
    xiaoqian_prisoner = JailPrisoner.objects.create(
        captor=captor,
        original_manor=manor,
        guest_template=xiaoqian_tpl,
        original_level=33,
        original_guest_name=xiaoqian_tpl.name,
        status=JailPrisoner.Status.HELD,
        loyalty=1,
        captured_loyalty=1,
        affinity=80,
        milestone_stage=2,
    )
    # 剧情门客允许察言观色并正常招募，招募后原主可重获、新主标记已持有。
    observed = observe_prisoner(captor, xiaoqian_prisoner.pk)
    assert observed.prisoner.observed_at is not None

    recruited = recruit_prisoner(captor, xiaoqian_prisoner.pk, rng=random.Random(1))
    assert recruited.recruited is True
    assert captor.guests.filter(template=xiaoqian_tpl).exists()
    progress.refresh_from_db()
    assert progress.xiaoqian_obtained is False
    assert QiannvProgress.objects.get(manor=captor).xiaoqian_obtained is True
    # 原主失去后可通过原途径再次获得聂小倩。
    assert grant_or_reserve(manor, progress, "xiaoqian") is True
    assert manor.guests.filter(template=xiaoqian_tpl).exists()

    # 剧情门客允许直接处决，处决后释放原主持有标记并允许重获。
    yan_tpl = GuestTemplate.objects.get(key="orig_yan_chixia")
    yan_prisoner = JailPrisoner.objects.create(
        captor=captor,
        original_manor=manor,
        guest_template=yan_tpl,
        original_level=40,
        original_guest_name=yan_tpl.name,
        status=JailPrisoner.Status.HELD,
        loyalty=50,
        captured_loyalty=50,
    )
    executed = execute_prisoner(captor, yan_prisoner.pk)
    assert executed.status == JailPrisoner.Status.EXECUTED
    progress.refresh_from_db()
    assert progress.yan_obtained is False
    assert grant_or_reserve(manor, progress, "yan") is True
    assert manor.guests.filter(template=yan_tpl).exists()


@pytest.mark.parametrize("rescue", [False, True])
def test_qiannv_real_battle_report_and_return(party, rescue, monkeypatch):
    manor, _, mission, ning, progress = party
    # 仅绕过异步队列，实际通过任务战斗引擎计算、压缩、读取并结算战报。
    if not rescue:
        progress.energy = 0
        progress.save(update_fields=["energy"])
    monkeypatch.setattr("battle.skills.skill_trigger_chance", lambda luck: 1.0)
    ning.agility = 2000
    # 单人出征须扛过首回合蓄力，才能在下一回合发动主动技能。
    ning.hp_bonus = 2_000_000
    ning.current_hp = ning.max_hp
    ning.save()
    run = execution.launch_mission(manor, mission, [ning.pk], {}, rescue=rescue, seed=410000)
    assert execution.finalize_mission_run(run)
    run.refresh_from_db()
    assert run.battle_report_id
    report = run.battle_report
    names = {member["name"] for member in report.defender_team}
    assert ("迎亲判官" in names) == rescue
    assert any("浩然正气" in e.get("skills", []) for row in report.rounds for e in row["events"])
    progress.refresh_from_db()
    if rescue:
        assert progress.energy == 0
    else:
        assert 0 < progress.energy <= 9 and progress.energy % 3 == 0


def test_task_page_hides_removed_story_section_and_rescue_before_obtaining_ning(
    manor_with_user, game_data, mission_templates
):
    _manor, client = manor_with_user
    page = client.get(reverse("gameplay:tasks"), {"mission": qiannv.MISSION_KEY})
    assert page.status_code == 200
    body = page.content.decode()
    assert "data-rescue-button" not in body
    assert 'aria-label="浩然正气"' not in body
    assert "兰若寺奇缘" not in body
    assert "抢亲敌阵与成败条件" not in body
    assert "宝箱掉落说明" not in body
    assert "迎亲判官" not in body
    assert "护身饰品" not in body


def test_bot_captor_release_destroys_story_prisoner_and_allows_reobtain(party, user_factory):
    from datetime import timedelta

    from gameplay.models import BotProfile, JailPrisoner
    from gameplay.services.jail import release_prisoner
    from gameplay.services.manor.core import ensure_manor
    from gameplay.services.qiannv_rewards import grant_or_reserve

    manor, _, _, _, progress = party
    progress.yan_obtained = True
    progress.save(update_fields=["yan_obtained"])

    bot_manor = ensure_manor(user_factory())
    now = timezone.now()
    BotProfile.objects.create(
        manor=bot_manor,
        prestige_band="mid",
        growth_seed=42,
        next_growth_at=now + timedelta(hours=1),
        abandon_at=now + timedelta(days=30),
        retire_at=now + timedelta(days=60),
    )
    template = GuestTemplate.objects.get(key="orig_yan_chixia")
    prisoner = JailPrisoner.objects.create(
        captor=bot_manor,
        original_manor=manor,
        guest_template=template,
        original_level=40,
        original_guest_name=template.name,
        status=JailPrisoner.Status.HELD,
        loyalty=1,
        captured_loyalty=1,
    )
    release_prisoner(bot_manor, prisoner.pk)
    prisoner.refresh_from_db()
    assert prisoner.status == JailPrisoner.Status.RELEASED
    assert not manor.guests.filter(template=template).exists()
    assert not bot_manor.guests.filter(template=template).exists()
    progress.refresh_from_db()
    assert progress.yan_obtained is False
    assert grant_or_reserve(manor, progress, "yan") is True
    assert manor.guests.filter(template=template).exists()


def test_converted_ning_template_counts_energy_not_magpie(party):
    manor, _, _, ning, progress = party
    progress.energy = 0
    progress.save(update_fields=["energy"])
    report = SimpleNamespace(
        rounds=[
            {
                "events": [
                    {
                        "actor_guest_id": ning.pk,
                        "actor_template_key": "guest_rarity_conversion_purple_1",
                        "skills": ["浩然正气"],
                        "side": "attacker",
                    }
                ]
            }
        ]
    )
    magpie_applied = record_qixi_magpie_progress_from_report(
        report, source_key="converted:1", attacker_manor_id=manor.pk
    )
    progress.refresh_from_db()
    assert magpie_applied == {}
    assert progress.energy == 1


def test_qiannv_guests_can_be_dismissed_and_reobtained_like_niulang(party):
    from gameplay.models import InventoryItem, ItemTemplate
    from gameplay.services.inventory.use import use_inventory_item
    from guests.services.roster import dismiss_guest

    manor, client, _mission, ning, progress = party
    progress.energy = 123
    progress.xiaoqian_obtained = True
    progress.yan_obtained = True
    progress.save(update_fields=["energy", "xiaoqian_obtained", "yan_obtained"])

    xiaoqian = create_guest_from_template(manor=manor, template=GuestTemplate.objects.get(key="orig_nie_xiaoqian"))
    yan = create_guest_from_template(manor=manor, template=GuestTemplate.objects.get(key="orig_yan_chixia"))

    # 详情页像牛郎一样展示「辞退门客」按钮。
    detail_html = client.get(reverse("guests:detail", args=[ning.pk])).content.decode()
    assert "辞退门客" in detail_html
    assert "不可辞退" not in detail_html

    # 辞退宁采臣：保留已积攒的正气，同时重置 ning_obtained 允许重新开卡招募。
    dismiss_guest(ning)
    progress.refresh_from_db()
    assert not progress.ning_obtained
    assert progress.energy == 123

    card_tpl, _ = ItemTemplate.objects.get_or_create(
        key="qn_ning_card",
        defaults={
            "name": "宁采臣门客卡",
            "effect_type": "tool",
            "is_usable": True,
            "effect_payload": {
                "action": "summon_guest",
                "exclusive_template_keys": ["orig_ning_caichen"],
                "choices": [{"template_key": "orig_ning_caichen", "weight": 100}],
            },
        },
    )
    card = InventoryItem.objects.create(manor=manor, template=card_tpl, quantity=1, bound_quantity=1)
    use_inventory_item(card, manor)
    progress.refresh_from_db()
    assert progress.ning_obtained
    assert progress.energy == 123
    assert manor.guests.filter(template__key="orig_ning_caichen").exists()

    # 辞退聂小倩与燕赤霞：分别重置已获得标记，允许重新积攒正气抢亲 / 重新触发奇遇。
    dismiss_guest(xiaoqian)
    dismiss_guest(yan)
    progress.refresh_from_db()
    assert not progress.xiaoqian_obtained
    assert not progress.yan_obtained
    record_qixi_magpie_progress_from_report(
        SimpleNamespace(rounds=_rounds(manor.guests.get(template__key="orig_ning_caichen"))),
        source_key="after_dismiss:1",
        attacker_manor_id=manor.pk,
    )
    progress.refresh_from_db()
    assert progress.energy == 126


def test_ning_detail_shows_magpie_style_progress_bar_without_jump_button(party):
    _manor, client, _mission, ning, progress = party
    progress.energy = 120
    progress.save(update_fields=["energy"])

    partial_html = client.get(reverse("guests:detail", args=[ning.pk])).content.decode()
    assert "前往兰若寺" not in partial_html
    assert "120 / 200" in partial_html
    assert 'class="qixi-magpie-bar"' in partial_html
    assert "width: 60%;" in partial_html
    assert "兰若寺似乎生出异变，请前往「倩女幽魂」任务中查看。" not in partial_html

    progress.energy = 200
    progress.save(update_fields=["energy"])
    full_html = client.get(reverse("guests:detail", args=[ning.pk])).content.decode()
    assert "前往兰若寺" not in full_html
    assert "兰若状态" not in full_html
    assert "200 / 200" in full_html
    assert "width: 100%;" in full_html
    assert "兰若寺似乎生出异变，请前往「倩女幽魂」任务中查看。" in full_html

    progress.xiaoqian_obtained = True
    progress.save(update_fields=["xiaoqian_obtained"])
    done_html = client.get(reverse("guests:detail", args=[ning.pk])).content.decode()
    assert "兰若状态" not in done_html
    assert "抢亲成功 · 聂小倩已获救" in done_html

    progress.xiaoqian_pending = True
    progress.save(update_fields=["xiaoqian_pending"])
    pending_html = client.get(reverse("guests:detail", args=[ning.pk])).content.decode()
    assert "抢亲成功 · 聂小倩待前往消息中心领取" in pending_html
    assert "待前往倩女幽魂任务迎接" not in pending_html


def test_full_capacity_qiannv_story_sends_claimable_mail_and_supports_bulk_claim(party, monkeypatch):
    from gameplay.models import Manor, Message
    from gameplay.services.utils.messages import create_message

    manor, client, mission, ning, progress = party
    run = execution.launch_mission(manor, mission, [ning.pk], {}, rescue=True)
    _report(run, ning, "attacker", 1)
    monkeypatch.setattr(qiannv.random, "random", lambda: 0.01)

    with monkeypatch.context() as patch:
        patch.setattr(Manor, "guest_capacity", manor.active_guest_count)
        assert execution.finalize_mission_run(run)

        progress.refresh_from_db()
        assert progress.xiaoqian_obtained and progress.xiaoqian_pending
        assert progress.yan_obtained and progress.yan_pending
        assert "前往消息中心领取聂小倩" in progress.last_event
        assert "前往消息中心领取燕赤霞" in progress.last_event

        reward_mails = list(Message.objects.filter(manor=manor, kind=Message.Kind.REWARD).order_by("id"))
        assert [mail.attachments["qiannv_guest"]["role"] for mail in reward_mails] == ["xiaoqian", "yan"]
        assert all(mail.has_protected_attachments for mail in reward_mails)

        # 任务页不再展示兰若寺奇缘区块与旧迎接按钮。
        task_html = client.get(reverse("gameplay:tasks"), {"mission": mission.key}).content.decode()
        assert "兰若寺奇缘" not in task_html
        assert "迎接聂小倩" not in task_html
        assert "迎接燕赤霞" not in task_html

        # 邮件详情页展示门客附件卡片，满员点击领取返回失败且邮件保留未领。
        detail_html = client.get(reverse("gameplay:view_message", args=[reward_mails[0].pk])).content.decode()
        assert "聂小倩" in detail_html
        assert "领取附件" in detail_html

        full_resp = client.post(
            reverse("gameplay:claim_attachment", args=[reward_mails[0].pk]),
            HTTP_ACCEPT="application/json",
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        assert full_resp.status_code == 400
        reward_mails[0].refresh_from_db()
        assert not reward_mails[0].is_claimed and reward_mails[0].is_deletion_protected

    # 额外放一封普通银两邮件，并仅留 1 个门客空位测试一键领取：银两与首位门客成功，另一位门客保留待领。
    silver_mail = create_message(
        manor=manor,
        kind=Message.Kind.REWARD,
        title="银两补助",
        attachments={"resources": {"silver": 100}},
    )
    with monkeypatch.context() as patch:
        patch.setattr(Manor, "guest_capacity", manor.active_guest_count + 1)
        bulk_resp = client.post(
            reverse("gameplay:claim_all_attachments"),
            HTTP_ACCEPT="application/json",
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        assert bulk_resp.status_code == 200
        payload = bulk_resp.json()
        assert payload["claimed_count"] == 2
        assert payload["failed_count"] == 1
        assert "聂小倩" in payload["summary"]

    silver_mail.refresh_from_db()
    reward_mails[0].refresh_from_db()
    reward_mails[1].refresh_from_db()
    assert silver_mail.is_claimed
    assert reward_mails[0].is_claimed and not reward_mails[0].is_deletion_protected
    assert not reward_mails[1].is_claimed and reward_mails[1].is_deletion_protected
    assert manor.guests.filter(template__key="orig_nie_xiaoqian").exists()
    assert not manor.guests.filter(template__key="orig_yan_chixia").exists()

    # 腾出空位后通过单封领取接口领取燕赤霞。
    claim_yan_resp = client.post(
        reverse("gameplay:claim_attachment", args=[reward_mails[1].pk]),
        HTTP_ACCEPT="application/json",
        HTTP_X_REQUESTED_WITH="XMLHttpRequest",
    )
    assert claim_yan_resp.status_code == 200
    assert "燕赤霞" in claim_yan_resp.json()["summary"]
    reward_mails[1].refresh_from_db()
    progress.refresh_from_db()
    assert reward_mails[1].is_claimed and not reward_mails[1].is_deletion_protected
    assert not progress.xiaoqian_pending and not progress.yan_pending
    assert manor.guests.filter(template__key="orig_yan_chixia").exists()


def test_backfill_qiannv_pending_claim_mail_migration_is_idempotent(party):
    from importlib import import_module

    from django.apps import apps
    from django.db import connection

    from gameplay.models import Message

    manor, _, _, _, progress = party
    progress.xiaoqian_obtained = True
    progress.xiaoqian_pending = True
    progress.yan_obtained = True
    progress.yan_pending = True
    progress.save(update_fields=["xiaoqian_obtained", "xiaoqian_pending", "yan_obtained", "yan_pending"])

    migration = import_module("gameplay.migrations.0359_qiannv_pending_claim_mail")
    migration.backfill_qiannv_pending_claim_mails(apps, SimpleNamespace(connection=connection))
    migration.backfill_qiannv_pending_claim_mails(apps, SimpleNamespace(connection=connection))

    reward_mails = list(Message.objects.filter(manor=manor, kind=Message.Kind.REWARD).order_by("id"))
    assert len(reward_mails) == 2
    assert {mail.attachments["qiannv_guest"]["role"] for mail in reward_mails} == {"xiaoqian", "yan"}
    assert all(mail.has_protected_attachments for mail in reward_mails)

    MissionTemplate.objects.filter(key=qiannv.MISSION_KEY).update(description="旧任务简介")
    desc_migration = import_module("gameplay.migrations.0360_qiannv_mission_description")
    desc_migration.sync_qiannv_mission_description(apps, SimpleNamespace(connection=connection))
    synced_desc = MissionTemplate.objects.get(key=qiannv.MISSION_KEY).description
    assert "八个纸人" in synced_desc
    assert "浩然正气" in synced_desc
    assert "《天地无极》" in synced_desc
    assert "10%" not in synced_desc and "2%" not in synced_desc and "天师道袍" not in synced_desc
