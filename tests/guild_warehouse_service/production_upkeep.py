from __future__ import annotations

from datetime import datetime, time, timedelta

import pytest
from django.utils import timezone

from guilds.models import Guild, GuildAnnouncement, GuildResourceLog, GuildTechnology, GuildWarehouse
from guilds.services import technology_production as production_service
from guilds.services.warehouse_config import ProductionItem


def _midday_now(*, days_offset: int = 0):
    target_date = timezone.localdate() + timedelta(days=days_offset)
    return timezone.make_aware(datetime.combine(target_date, time(12, 0)), timezone.get_current_timezone())


@pytest.mark.django_db
def test_daily_production_prioritizes_rarity_then_exchange_cost_and_stops_on_shortage(django_user_model, monkeypatch):
    founder = django_user_model.objects.create_user(username="guild_production_upkeep", password="pass123")
    guild = Guild.objects.create(
        name="产出维护测试帮",
        founder=founder,
        is_active=True,
        silver=181,
    )
    grain = GuildWarehouse.objects.create(guild=guild, item_key="grain", quantity=271)
    tech_alpha = GuildTechnology.objects.create(guild=guild, tech_key="tech_alpha", level=1)
    tech_beta = GuildTechnology.objects.create(guild=guild, tech_key="tech_beta", level=1)
    now = _midday_now()

    monkeypatch.setattr(production_service, "PRODUCTION_TECH_KEYS", ("tech_alpha", "tech_beta"))
    monkeypatch.setattr(
        production_service,
        "TECHNOLOGY_NODE_BY_KEY",
        {
            "tech_alpha": {"production_interval_days": 1},
            "tech_beta": {"production_interval_days": 1},
        },
    )
    monkeypatch.setattr(
        production_service,
        "get_technology_production_items",
        lambda tech_key, _level: {
            "tech_alpha": [
                ProductionItem("purple_item", 1, 10),
                ProductionItem("orange_low_item", 1, 2),
            ],
            "tech_beta": [ProductionItem("orange_high_item", 1, 3)],
        }[tech_key],
    )
    monkeypatch.setattr(
        production_service,
        "get_item_rarity_map",
        lambda item_keys: {
            "purple_item": "purple",
            "orange_low_item": "orange",
            "orange_high_item": "orange",
        },
    )
    monkeypatch.setattr(production_service.random, "shuffle", lambda _items: None)

    result = production_service.process_guild_technology_production(guild.pk, now=now)

    guild.refresh_from_db()
    grain.refresh_from_db()
    tech_alpha.refresh_from_db()
    tech_beta.refresh_from_db()

    assert result.due_tech_keys == ("tech_alpha", "tech_beta")
    assert result.deferred_tech_keys == ("tech_alpha",)
    assert result.produced_item_count == 1
    assert result.silver_spent == 180
    assert result.grain_spent == 270
    assert result.stopped_item_key == "orange_low_item"
    assert guild.silver == 1
    assert grain.quantity == 1
    assert grain.total_exchanged == 0
    assert GuildWarehouse.objects.get(guild=guild, item_key="orange_high_item").quantity == 1
    assert not GuildWarehouse.objects.filter(guild=guild, item_key="orange_low_item").exists()
    assert not GuildWarehouse.objects.filter(guild=guild, item_key="purple_item").exists()
    # 欠维护未完整产出的科技保留原冷却，仅完整产出的科技推进 last_production_at。
    assert tech_alpha.last_production_at is None
    assert tech_beta.last_production_at == now

    resource_log = GuildResourceLog.objects.get(guild=guild, action="production")
    assert resource_log.silver_change == -180
    assert resource_log.grain_change == -270
    assert resource_log.created_at == now
    assert resource_log.note.startswith(f"资源不足[{timezone.localdate(now).isoformat()}]")
    assert "停止于orange_low_item" in resource_log.note


@pytest.mark.django_db
def test_daily_production_randomizes_equal_priority_items(django_user_model, monkeypatch):
    founder = django_user_model.objects.create_user(username="guild_production_tie", password="pass123")
    guild = Guild.objects.create(name="产出同优先级测试帮", founder=founder, is_active=True, silver=121)
    GuildWarehouse.objects.create(guild=guild, item_key="grain", quantity=181)
    tech_alpha = GuildTechnology.objects.create(guild=guild, tech_key="tech_alpha", level=1)
    tech_beta = GuildTechnology.objects.create(guild=guild, tech_key="tech_beta", level=1)
    now = _midday_now()

    monkeypatch.setattr(production_service, "PRODUCTION_TECH_KEYS", ("tech_alpha", "tech_beta"))
    monkeypatch.setattr(
        production_service,
        "TECHNOLOGY_NODE_BY_KEY",
        {
            "tech_alpha": {"production_interval_days": 1},
            "tech_beta": {"production_interval_days": 1},
        },
    )
    monkeypatch.setattr(
        production_service,
        "get_technology_production_items",
        lambda tech_key, _level: {
            "tech_alpha": [ProductionItem("tie_first", 1, 2)],
            "tech_beta": [ProductionItem("tie_second", 1, 2)],
        }[tech_key],
    )
    monkeypatch.setattr(
        production_service,
        "get_item_rarity_map",
        lambda _item_keys: {"tie_first": "orange", "tie_second": "orange"},
    )
    monkeypatch.setattr(production_service.random, "shuffle", lambda items: items.reverse())

    result = production_service.process_guild_technology_production(guild.pk, now=now)

    tech_alpha.refresh_from_db()
    tech_beta.refresh_from_db()
    assert result.produced_item_count == 1
    assert result.stopped_item_key == "tie_first"
    assert result.deferred_tech_keys == ("tech_alpha",)
    assert not GuildWarehouse.objects.filter(guild=guild, item_key="tie_first").exists()
    assert GuildWarehouse.objects.get(guild=guild, item_key="tie_second").quantity == 1
    assert tech_alpha.last_production_at is None
    assert tech_beta.last_production_at == now


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("silver", "grain"),
    [(60, 1_000), (1_000, 90), (0, 0)],
    ids=["silver-shortage", "grain-shortage", "all-shortage"],
)
def test_daily_production_defers_whole_tech_when_either_resource_is_insufficient(
    django_user_model, monkeypatch, django_capture_on_commit_callbacks, silver, grain
):
    founder = django_user_model.objects.create_user(
        username=f"guild_production_shortage_{silver}_{grain}", password="pass123"
    )
    guild = Guild.objects.create(
        name=f"资源不足测试帮{silver}-{grain}",
        founder=founder,
        is_active=True,
        silver=silver,
    )
    grain_row = GuildWarehouse.objects.create(guild=guild, item_key="grain", quantity=grain)
    tech_alpha = GuildTechnology.objects.create(guild=guild, tech_key="tech_alpha", level=1)
    now = _midday_now()

    monkeypatch.setattr(production_service, "PRODUCTION_TECH_KEYS", ("tech_alpha",))
    monkeypatch.setattr(
        production_service,
        "TECHNOLOGY_NODE_BY_KEY",
        {"tech_alpha": {"name": "限产科技", "production_interval_days": 1}},
    )
    monkeypatch.setattr(
        production_service,
        "get_technology_production_items",
        lambda *_args: [ProductionItem("limited_item", 2, 1)],
    )
    monkeypatch.setattr(
        production_service,
        "get_item_rarity_map",
        lambda _item_keys: {"limited_item": "green"},
    )

    with django_capture_on_commit_callbacks(execute=True):
        first = production_service.process_guild_technology_production(guild.pk, now=now)

    guild.refresh_from_db()
    grain_row.refresh_from_db()
    tech_alpha.refresh_from_db()
    assert first.produced_item_count == 0
    assert first.silver_spent == 0
    assert first.grain_spent == 0
    assert first.stopped_item_key == "limited_item"
    assert first.deferred_tech_keys == ("tech_alpha",)
    assert guild.silver == silver
    assert grain_row.quantity == grain
    assert not GuildWarehouse.objects.filter(guild=guild, item_key="limited_item").exists()
    assert tech_alpha.last_production_at is None
    assert GuildAnnouncement.objects.filter(guild=guild).count() == 1

    # 同日重试在资源仍不足整项科技时保持幂等：不扣费、不产出部分物品、不重复公告。
    with django_capture_on_commit_callbacks(execute=True):
        second = production_service.process_guild_technology_production(guild.pk, now=now + timedelta(minutes=30))

    guild.refresh_from_db()
    grain_row.refresh_from_db()
    tech_alpha.refresh_from_db()
    assert second.produced_item_count == 0
    assert second.silver_spent == 0
    assert second.grain_spent == 0
    assert second.deferred_tech_keys == ("tech_alpha",)
    assert guild.silver == silver
    assert grain_row.quantity == grain
    assert not GuildWarehouse.objects.filter(guild=guild, item_key="limited_item").exists()
    assert tech_alpha.last_production_at is None
    assert GuildAnnouncement.objects.filter(guild=guild).count() == 1

    # 补足整项维护成本后可原子产出全部 2 件并推进冷却，再次同日重试不再重复产出。
    Guild.objects.filter(pk=guild.pk).update(silver=120)
    GuildWarehouse.objects.filter(pk=grain_row.pk).update(quantity=180)
    settled_at = now + timedelta(hours=1)
    third = production_service.process_guild_technology_production(guild.pk, now=settled_at)
    fourth = production_service.process_guild_technology_production(guild.pk, now=settled_at + timedelta(minutes=5))

    tech_alpha.refresh_from_db()
    assert third.produced_item_count == 2
    assert third.silver_spent == 120
    assert third.grain_spent == 180
    assert third.deferred_tech_keys == ()
    assert GuildWarehouse.objects.get(guild=guild, item_key="limited_item").quantity == 2
    assert tech_alpha.last_production_at == settled_at
    assert fourth.due_tech_keys == ()
    assert fourth.produced_item_count == 0
    assert GuildWarehouse.objects.get(guild=guild, item_key="limited_item").quantity == 2


@pytest.mark.django_db
def test_multi_item_tech_defers_atomically_while_cheaper_tech_settles(
    django_user_model, monkeypatch, django_capture_on_commit_callbacks
):
    founder = django_user_model.objects.create_user(username="guild_production_atomic", password="pass123")
    guild = Guild.objects.create(name="原子结算测试帮", founder=founder, is_active=True, silver=240)
    grain_row = GuildWarehouse.objects.create(guild=guild, item_key="grain", quantity=360)
    tech_alpha = GuildTechnology.objects.create(guild=guild, tech_key="tech_alpha", level=1)
    tech_beta = GuildTechnology.objects.create(guild=guild, tech_key="tech_beta", level=1)
    now = _midday_now()

    monkeypatch.setattr(production_service, "PRODUCTION_TECH_KEYS", ("tech_alpha", "tech_beta"))
    monkeypatch.setattr(
        production_service,
        "TECHNOLOGY_NODE_BY_KEY",
        {
            "tech_alpha": {"name": "多条目高优科技", "production_interval_days": 3},
            "tech_beta": {"name": "轻量科技", "production_interval_days": 1},
        },
    )
    monkeypatch.setattr(
        production_service,
        "get_technology_production_items",
        lambda tech_key, _level: {
            "tech_alpha": [
                ProductionItem("orange_box", 1, 3),
                ProductionItem("purple_box", 1, 2),
            ],
            "tech_beta": [ProductionItem("green_box", 1, 1)],
        }[tech_key],
    )
    monkeypatch.setattr(
        production_service,
        "get_item_rarity_map",
        lambda _keys: {
            "orange_box": "orange",
            "purple_box": "purple",
            "green_box": "green",
        },
    )
    monkeypatch.setattr(production_service.random, "shuffle", lambda _items: None)

    with django_capture_on_commit_callbacks(execute=True):
        result = production_service.process_guild_technology_production(guild.pk, now=now)

    guild.refresh_from_db()
    grain_row.refresh_from_db()
    tech_alpha.refresh_from_db()
    tech_beta.refresh_from_db()
    assert result.produced_item_count == 1
    assert result.silver_spent == 60
    assert result.grain_spent == 90
    assert result.stopped_item_key == "orange_box"
    assert result.deferred_tech_keys == ("tech_alpha",)
    assert guild.silver == 180
    assert grain_row.quantity == 270
    assert not GuildWarehouse.objects.filter(guild=guild, item_key="orange_box").exists()
    assert not GuildWarehouse.objects.filter(guild=guild, item_key="purple_box").exists()
    assert GuildWarehouse.objects.get(guild=guild, item_key="green_box").quantity == 1
    assert tech_alpha.last_production_at is None
    assert tech_beta.last_production_at == now

    with django_capture_on_commit_callbacks(execute=True):
        retry = production_service.process_guild_technology_production(guild.pk, now=now + timedelta(minutes=10))

    assert retry.produced_item_count == 0
    assert retry.deferred_tech_keys == ("tech_alpha",)
    assert not GuildWarehouse.objects.filter(guild=guild, item_key="orange_box").exists()
    assert GuildAnnouncement.objects.filter(guild=guild).count() == 1


@pytest.mark.django_db
def test_shortage_notification_dedup_uses_now_baseline_and_front_marker(
    django_user_model, monkeypatch, django_capture_on_commit_callbacks
):
    founder = django_user_model.objects.create_user(username="guild_production_dedup", password="pass123")
    guild = Guild.objects.create(name="通知去重测试帮", founder=founder, is_active=True, silver=0)
    GuildWarehouse.objects.create(guild=guild, item_key="grain", quantity=0)
    long_keys = tuple(f"very_long_production_tech_key_name_{idx:02d}" for idx in range(10))
    for tech_key in long_keys:
        GuildTechnology.objects.create(guild=guild, tech_key=tech_key, level=1)

    target_day = _midday_now(days_offset=-2)
    monkeypatch.setattr(production_service, "PRODUCTION_TECH_KEYS", long_keys)
    monkeypatch.setattr(
        production_service,
        "TECHNOLOGY_NODE_BY_KEY",
        {tech_key: {"name": tech_key, "production_interval_days": 1} for tech_key in long_keys},
    )
    monkeypatch.setattr(
        production_service,
        "get_technology_production_items",
        lambda tech_key, _level: [ProductionItem(f"item_{tech_key}", 1, 1)],
    )
    monkeypatch.setattr(
        production_service,
        "get_item_rarity_map",
        lambda keys: {key: "green" for key in keys},
    )
    monkeypatch.setattr(production_service.random, "shuffle", lambda _items: None)

    with django_capture_on_commit_callbacks(execute=True):
        production_service.process_guild_technology_production(guild.pk, now=target_day)
    with django_capture_on_commit_callbacks(execute=True):
        production_service.process_guild_technology_production(guild.pk, now=target_day + timedelta(minutes=1))

    logs = list(GuildResourceLog.objects.filter(guild=guild, action="production").order_by("pk"))
    assert len(logs) == 2
    assert logs[0].created_at == target_day
    assert logs[0].note.startswith(f"资源不足[{timezone.localdate(target_day).isoformat()}]")
    assert len(logs[0].note) == 200
    assert GuildAnnouncement.objects.filter(guild=guild).count() == 1

    with django_capture_on_commit_callbacks(execute=True):
        production_service.process_guild_technology_production(guild.pk, now=target_day + timedelta(days=1))

    assert GuildAnnouncement.objects.filter(guild=guild).count() == 2
