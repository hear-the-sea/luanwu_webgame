from __future__ import annotations

from datetime import timedelta

import pytest
from django.db import transaction
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone

from battle.models import TroopTemplate
from core.exceptions import TradeValidationError
from gameplay.models import (
    Building,
    BuildingType,
    ItemTemplate,
    Manor,
    Message,
    PlayerTroop,
    ResourceType,
    TroopBankStorage,
)
from gameplay.selectors.home import get_home_context
from gameplay.services.inventory.core import set_warehouse_grain_quantity_locked
from gameplay.services.manor.core import ensure_manor
from gameplay.services.manor.troop_bank import deposit_troops_to_bank, withdraw_troops_from_bank
from gameplay.services.resources import (
    load_resource_production_basis,
    settle_resource_production_locked,
    sync_resource_production_batch,
)
from gameplay.utils.resource_calculator import BANK_TROOP_SILVER_COST_PER_DAY, UPKEEP_ATTRITION_INTERVAL_SECONDS
from guests.models import Guest, GuestStatus, GuestTemplate

pytestmark = pytest.mark.django_db


def _ensure_grain_template() -> ItemTemplate:
    template, _ = ItemTemplate.objects.get_or_create(
        key="grain",
        defaults={"name": "粮食", "effect_type": ItemTemplate.EffectType.RESOURCE},
    )
    return template


def _setup_clean_manor(django_user_model, username: str, *, silver: int = 0, grain: int = 0, retainer_count: int = 0):
    user = django_user_model.objects.create_user(username=username, password="pass12345")
    manor = ensure_manor(user)
    Building.objects.filter(manor=manor).delete()
    now = timezone.now()
    Manor.objects.filter(pk=manor.pk).update(
        silver=silver,
        grain=grain,
        retainer_count=retainer_count,
        resource_updated_at=now,
        bank_silver_upkeep_remainder=0,
        silver_deficit_seconds=0,
        grain_deficit_seconds=0,
    )
    grain_template = _ensure_grain_template()
    with transaction.atomic():
        locked = Manor.objects.select_for_update().get(pk=manor.pk)
        set_warehouse_grain_quantity_locked(locked, grain, grain_template=grain_template)
    manor.refresh_from_db()
    return manor, now


def _add_production_building(manor: Manor, *, key: str, resource_type: str, rate: int) -> None:
    bt, _ = BuildingType.objects.get_or_create(
        key=key,
        defaults={
            "name": f"测试建筑-{key}",
            "resource_type": resource_type,
            "base_rate_per_hour": rate,
        },
    )
    Building.objects.create(manor=manor, building_type=bt, level=1)


def _troop(key: str, name: str, *, priority: int = 10) -> TroopTemplate:
    tpl, _ = TroopTemplate.objects.get_or_create(
        key=key,
        defaults={"name": name, "priority": priority, "default_count": 0},
    )
    return tpl


@override_settings(GAME_TIME_MULTIPLIER=1, RESOURCE_SYNC_MIN_INTERVAL_SECONDS=0)
def test_bank_troop_silver_upkeep_is_exact_across_single_day_and_minute_ticks(django_user_model):
    manor_once, base_time = _setup_clean_manor(django_user_model, "bank_fee_once", silver=500, grain=1000)
    manor_ticks, _ = _setup_clean_manor(django_user_model, "bank_fee_ticks", silver=500, grain=1000)
    Manor.objects.filter(pk=manor_ticks.pk).update(resource_updated_at=base_time)
    troop_tpl = _troop("dao_ke", "刀客")
    TroopBankStorage.objects.create(manor=manor_once, troop_template=troop_tpl, count=10)
    TroopBankStorage.objects.create(manor=manor_ticks, troop_template=troop_tpl, count=10)

    # 1. 一次性结算 24 小时：10 名钱庄护院扣 100 银两 + 240 粮食
    with transaction.atomic():
        locked = Manor.objects.select_for_update().get(pk=manor_once.pk)
        settled = settle_resource_production_locked(locked, now=base_time + timedelta(hours=24))
    manor_once.refresh_from_db()
    assert settled == {ResourceType.SILVER: -100, ResourceType.GRAIN: -240}
    assert manor_once.silver == 400
    assert manor_once.grain == 760
    assert manor_once.bank_silver_upkeep_remainder == 0

    # 2. 按每 1 分钟连续结算 1440 次（同样 24 小时）：累计银两扣减与一次性结算完全一致
    for minute in range(1, 1441):
        with transaction.atomic():
            locked = Manor.objects.select_for_update().get(pk=manor_ticks.pk)
            settle_resource_production_locked(locked, now=base_time + timedelta(minutes=minute))
    manor_ticks.refresh_from_db()
    assert manor_ticks.silver == 400
    assert manor_ticks.bank_silver_upkeep_remainder == 0
    assert not Message.objects.filter(manor=manor_ticks).exists()


@override_settings(GAME_TIME_MULTIPLIER=1, RESOURCE_SYNC_MIN_INTERVAL_SECONDS=0)
def test_positive_net_silver_rate_does_not_lose_silver_on_short_ticks(django_user_model):
    manor, base_time = _setup_clean_manor(django_user_model, "bank_fee_positive_net", silver=500, grain=5000)
    _add_production_building(manor, key="test_silver_pos_net", resource_type=ResourceType.SILVER, rate=50)
    _add_production_building(manor, key="test_grain_pos_net", resource_type=ResourceType.GRAIN, rate=500)
    troop_tpl = _troop("dao_ke", "刀客")
    # 100 名钱庄护院：约 41.67 银两/时，低于 50 银两/时产银
    TroopBankStorage.objects.create(manor=manor, troop_template=troop_tpl, count=100)

    for minute in range(1, 61):
        with transaction.atomic():
            locked = Manor.objects.select_for_update().get(pk=manor.pk)
            settle_resource_production_locked(locked, now=base_time + timedelta(minutes=minute))

    manor.refresh_from_db()
    assert manor.silver >= 500
    assert manor.bank_silver_upkeep_remainder == 0
    assert manor.silver_deficit_seconds == 0


@override_settings(GAME_TIME_MULTIPLIER=1, RESOURCE_SYNC_MIN_INTERVAL_SECONDS=0)
def test_silver_deficit_dismisses_unpaid_bank_troops_every_6h_with_low_tier_priority_and_mail(
    django_user_model,
    monkeypatch,
):
    manor, base_time = _setup_clean_manor(django_user_model, "bank_silver_deficit", silver=0, grain=100_000)
    # 100 银两/时可覆盖 floor(100 * 24 / 10) = 240 名钱庄护院
    _add_production_building(manor, key="test_silver_partial", resource_type=ResourceType.SILVER, rate=100)
    _add_production_building(manor, key="test_grain_plenty", resource_type=ResourceType.GRAIN, rate=5000)

    scout = _troop("scout", "探子", priority=1)
    dao = _troop("dao_ke", "刀客", priority=2)
    qiang = _troop("qiang_bing", "枪兵", priority=3)
    elite = _troop("dao_sheng", "刀圣", priority=4)
    cavalry = _troop("bloodthirsty_cavalry", "嗜血铁骑", priority=5)

    tier_map = {
        "scout": {"tech_level": 0},
        "dao_ke": {"tech_level": 1},
        "qiang_bing": {"tech_level": 1},
        "dao_sheng": {"tech_level": 7},
        "bloodthirsty_cavalry": {"tech_level": 1, "guild_only": True},
    }
    monkeypatch.setattr("gameplay.services.recruitment.templates.get_recruit_config", lambda key: tier_map.get(key))

    # 总钱庄护院 640 名，其中可覆盖 240 名，未付清 400 名；
    # 满 6 小时应裁减 ceil(400 * 0.25) = 100 名：
    # - 探子 (tier 0) 20 名全清
    # - 剩余 80 名按 1 阶比例分配：刀客 300 : 枪兵 100 => 刀客 60、枪兵 20
    # - 7 阶刀圣 (120) 与帮会精骑 (100) 毫发无损
    TroopBankStorage.objects.create(manor=manor, troop_template=scout, count=20)
    TroopBankStorage.objects.create(manor=manor, troop_template=dao, count=300)
    TroopBankStorage.objects.create(manor=manor, troop_template=qiang, count=100)
    TroopBankStorage.objects.create(manor=manor, troop_template=elite, count=120)
    TroopBankStorage.objects.create(manor=manor, troop_template=cavalry, count=100)

    # 先过 5 小时：不足 6 小时，仅累计欠费秒数，不裁兵不发邮件
    with transaction.atomic():
        locked = Manor.objects.select_for_update().get(pk=manor.pk)
        settle_resource_production_locked(locked, now=base_time + timedelta(hours=5))
    manor.refresh_from_db()
    assert manor.silver_deficit_seconds == 5 * 3600
    assert TroopBankStorage.objects.get(manor=manor, troop_template=scout).count == 20
    assert not Message.objects.filter(manor=manor).exists()

    # 再过 1 小时（累计满 6 小时）：触发第 1 批裁减
    with transaction.atomic():
        locked = Manor.objects.select_for_update().get(pk=manor.pk)
        settle_resource_production_locked(locked, now=base_time + timedelta(hours=6))

    manor.refresh_from_db()
    assert manor.silver_deficit_seconds == 0
    assert not TroopBankStorage.objects.filter(manor=manor, troop_template=scout).exists()
    assert TroopBankStorage.objects.get(manor=manor, troop_template=dao).count == 240
    assert TroopBankStorage.objects.get(manor=manor, troop_template=qiang).count == 80
    assert TroopBankStorage.objects.get(manor=manor, troop_template=elite).count == 120
    assert TroopBankStorage.objects.get(manor=manor, troop_template=cavalry).count == 100

    mails = list(Message.objects.filter(manor=manor, kind=Message.Kind.SYSTEM))
    assert len(mails) == 1
    assert "保管费不足" in mails[0].title
    assert "1 批" in mails[0].body
    assert "100 名" in mails[0].body
    assert "探子：20 名" in mails[0].body
    assert "刀客：60 名" in mails[0].body
    assert "枪兵：20 名" in mails[0].body


@override_settings(GAME_TIME_MULTIPLIER=1, RESOURCE_SYNC_MIN_INTERVAL_SECONDS=0)
def test_silver_deficit_handles_zero_crossing_multi_batch_and_recovery(django_user_model):
    manor, base_time = _setup_clean_manor(django_user_model, "bank_silver_cross", silver=100, grain=100_000)
    _add_production_building(manor, key="test_grain_cross", resource_type=ResourceType.GRAIN, rate=5000)
    dao = _troop("dao_ke", "刀客")
    # 240 名钱庄护院 => 100 银两/时；初始 100 银两够撑 1 小时
    # 离线 19 小时 => 前 1 小时耗尽银两 + 后 18 小时欠费（3 批：60 + 45 + 34 = 139 名）
    TroopBankStorage.objects.create(manor=manor, troop_template=dao, count=240)

    with transaction.atomic():
        locked = Manor.objects.select_for_update().get(pk=manor.pk)
        settle_resource_production_locked(locked, now=base_time + timedelta(hours=19))

    manor.refresh_from_db()
    assert manor.silver == 0
    assert manor.silver_deficit_seconds == 0
    assert TroopBankStorage.objects.get(manor=manor, troop_template=dao).count == 101
    mails = list(Message.objects.filter(manor=manor, kind=Message.Kind.SYSTEM))
    assert len(mails) == 1
    assert "3 批" in mails[0].body
    assert "139 名" in mails[0].body

    # 补充银两后欠费恢复，先累计 3 小时欠费再补钱应清零欠费秒数
    with transaction.atomic():
        locked = Manor.objects.select_for_update().get(pk=manor.pk)
        settle_resource_production_locked(locked, now=base_time + timedelta(hours=22))
    manor.refresh_from_db()
    assert manor.silver_deficit_seconds == 3 * 3600

    Manor.objects.filter(pk=manor.pk).update(silver=5000)
    with transaction.atomic():
        locked = Manor.objects.select_for_update().get(pk=manor.pk)
        settle_resource_production_locked(locked, now=base_time + timedelta(hours=23))
    manor.refresh_from_db()
    assert manor.silver_deficit_seconds == 0
    assert TroopBankStorage.objects.get(manor=manor, troop_template=dao).count == 101


@override_settings(GAME_TIME_MULTIPLIER=1, RESOURCE_SYNC_MIN_INTERVAL_SECONDS=0)
def test_grain_deficit_dismisses_manor_troops_before_bank_troops_and_preserves_guests_and_retainers(
    django_user_model,
    monkeypatch,
):
    manor, base_time = _setup_clean_manor(
        django_user_model,
        "grain_deficit_order",
        silver=500_000,
        grain=0,
        retainer_count=50,
    )
    # 产粮 200/时，1 名门客耗 100 + 50 家丁耗 50 => 仅剩 50 产粮可供养护院
    _add_production_building(manor, key="test_grain_low", resource_type=ResourceType.GRAIN, rate=200)
    _add_production_building(manor, key="test_silver_rich", resource_type=ResourceType.SILVER, rate=5000)

    guest_tpl = GuestTemplate.objects.create(
        key="grain_deficit_guest",
        name="受试门客",
        archetype="military",
        rarity="orange",
    )
    guest = Guest.objects.create(manor=manor, template=guest_tpl, current_hp=500, status=GuestStatus.IDLE)

    low_tpl = _troop("dao_ke", "刀客", priority=1)
    high_tpl = _troop("dao_sheng", "刀圣", priority=2)
    tier_map = {"dao_ke": {"tech_level": 1}, "dao_sheng": {"tech_level": 7}}
    monkeypatch.setattr("gameplay.services.recruitment.templates.get_recruit_config", lambda key: tier_map.get(key))

    # 庄园护院 30 名（20 刀客 + 10 刀圣），钱庄护院 120 名（60 刀客 + 60 刀圣），共 150 名护院
    # 可供养 50 名 => 未付清 100 名；满 12 小时 = 2 批：25 + 19 = 44 名
    # 裁减顺序：先清空庄园 30 名（20 刀客 + 10 刀圣），再从钱庄裁减低阶刀客 14 名
    manor_low = PlayerTroop.objects.create(manor=manor, troop_template=low_tpl, count=20)
    manor_high = PlayerTroop.objects.create(manor=manor, troop_template=high_tpl, count=10)
    bank_low = TroopBankStorage.objects.create(manor=manor, troop_template=low_tpl, count=60)
    bank_high = TroopBankStorage.objects.create(manor=manor, troop_template=high_tpl, count=60)

    with transaction.atomic():
        locked = Manor.objects.select_for_update().get(pk=manor.pk)
        settle_resource_production_locked(locked, now=base_time + timedelta(hours=12))

    manor.refresh_from_db()
    guest.refresh_from_db()
    manor_low.refresh_from_db()
    manor_high.refresh_from_db()
    bank_low.refresh_from_db()
    bank_high.refresh_from_db()

    assert manor.grain == 0
    assert manor.grain_deficit_seconds == 0
    assert manor.retainer_count == 50
    assert guest.status == GuestStatus.IDLE
    assert guest.current_hp == 500
    assert manor_low.count == 0
    assert manor_high.count == 0
    assert bank_low.count == 46
    assert bank_high.count == 60

    mails = list(Message.objects.filter(manor=manor, kind=Message.Kind.SYSTEM))
    assert len(mails) == 1
    assert "粮食不足" in mails[0].title
    assert "2 批" in mails[0].body
    assert "44 名" in mails[0].body
    assert "庄园护院" in mails[0].body
    assert "钱庄护院" in mails[0].body


@override_settings(GAME_TIME_MULTIPLIER=1, RESOURCE_SYNC_MIN_INTERVAL_SECONDS=0)
def test_grain_deficit_with_zero_troops_does_not_accrue_or_send_mail(django_user_model):
    manor, base_time = _setup_clean_manor(
        django_user_model, "grain_deficit_no_troops", silver=1000, grain=0, retainer_count=30
    )
    guest_tpl = GuestTemplate.objects.create(
        key="grain_deficit_only_guest",
        name="孤身门客",
        archetype="military",
        rarity="blue",
    )
    Guest.objects.create(manor=manor, template=guest_tpl, current_hp=200, status=GuestStatus.IDLE)

    with transaction.atomic():
        locked = Manor.objects.select_for_update().get(pk=manor.pk)
        settle_resource_production_locked(locked, now=base_time + timedelta(hours=24))

    manor.refresh_from_db()
    assert manor.grain_deficit_seconds == 0
    assert manor.retainer_count == 30
    assert Guest.objects.filter(manor=manor).count() == 1
    assert not Message.objects.filter(manor=manor).exists()


@override_settings(GAME_TIME_MULTIPLIER=1, RESOURCE_SYNC_MIN_INTERVAL_SECONDS=0)
def test_troop_bank_withdraw_and_deposit_settle_before_transfer_preventing_fee_evasion(django_user_model):
    manor, base_time = _setup_clean_manor(django_user_model, "bank_settle_before_move", silver=500, grain=5000)
    dao = _troop("dao_ke", "刀客")
    TroopBankStorage.objects.create(manor=manor, troop_template=dao, count=10)
    # 12 小时前存放 10 名护院（应扣 50 银两）
    Manor.objects.filter(pk=manor.pk).update(resource_updated_at=base_time - timedelta(hours=12))

    withdraw_troops_from_bank(manor, "dao_ke", 10)
    manor.refresh_from_db()
    assert manor.silver == 450
    assert not TroopBankStorage.objects.filter(manor=manor, troop_template=dao).exists()
    assert PlayerTroop.objects.get(manor=manor, troop_template=dao).count == 10

    # 再次存入并在 0 银两状态下经过 6 小时后，直接尝试全额取出必须先被欠费裁减拦截（10 -> 7）；
    # 随后按可用数量 7 取出时，裁减、邮件与取出在同一事务内原子提交。
    deposit_troops_to_bank(manor, "dao_ke", 10)
    Manor.objects.filter(pk=manor.pk).update(
        silver=0,
        resource_updated_at=timezone.now() - timedelta(seconds=UPKEEP_ATTRITION_INTERVAL_SECONDS + 5),
    )
    with pytest.raises(TradeValidationError, match="当前仅有 7"):
        withdraw_troops_from_bank(manor, "dao_ke", 10)
    withdraw_troops_from_bank(manor, "dao_ke", 7)
    assert not TroopBankStorage.objects.filter(manor=manor, troop_template=dao).exists()
    assert PlayerTroop.objects.get(manor=manor, troop_template=dao).count == 7
    assert Message.objects.filter(manor=manor, kind=Message.Kind.SYSTEM, title__contains="保管费不足").count() == 1


@override_settings(GAME_TIME_MULTIPLIER=1, RESOURCE_SYNC_MIN_INTERVAL_SECONDS=0)
def test_batch_resource_sync_and_bank_home_ui_reflect_bank_silver_fee(django_user_model, client):
    manor, base_time = _setup_clean_manor(django_user_model, "bank_batch_and_ui", silver=0, grain=50000)
    _add_production_building(manor, key="test_grain_ui", resource_type=ResourceType.GRAIN, rate=5000)
    dao = _troop("dao_ke", "刀客")
    TroopBankStorage.objects.create(manor=manor, troop_template=dao, count=20)
    Manor.objects.filter(pk=manor.pk).update(resource_updated_at=base_time)

    # 先验证批量结算路径触发 6 小时裁减（20 -> 15）与邮件
    processed = sync_resource_production_batch(
        [manor.pk],
        now=base_time + timedelta(hours=6),
    )
    assert processed == 1
    assert TroopBankStorage.objects.get(manor=manor, troop_template=dao).count == 15
    assert Message.objects.filter(manor=manor, kind=Message.Kind.SYSTEM).count() == 1

    # 验证首页 selector 与 Read Basis 复用
    basis = load_resource_production_basis(manor)
    assert basis.bank_troop_count == 15
    assert basis.bank_troop_silver_cost_per_day == 15 * BANK_TROOP_SILVER_COST_PER_DAY
    home_ctx = get_home_context(manor, production_basis=basis)
    assert home_ctx["bank_troop_silver_cost_per_day"] == 150

    # 验证钱庄页面展示保管费标准和当前每日费用
    client.force_login(manor.user)
    resp = client.get(reverse("trade:trade"), {"tab": "bank"})
    assert resp.status_code == 200
    html = resp.content.decode("utf-8")
    assert "每名钱庄护院每天收取 10 银两保管费" in html
    assert "当前预计 150 银两/日" in html
