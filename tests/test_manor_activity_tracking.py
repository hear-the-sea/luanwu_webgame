from __future__ import annotations

from datetime import timedelta
from importlib import import_module
from types import SimpleNamespace

import pytest
from django.apps import apps
from django.db import OperationalError, connection
from django.test import RequestFactory
from django.utils import timezone

from core.middleware.online_presence import OnlinePresenceMiddleware
from gameplay.models import BotProfile, Manor
from gameplay.services.manor.activity import (
    MANOR_ACTIVITY_TOUCH_INTERVAL_SECONDS,
    _reset_activity_touch_cache,
    touch_real_manor_activity,
)
from gameplay.services.virtual_player_core.growth_control import collect_real_player_growth_samples
from gameplay.services.virtual_player_core.projection import CANONICAL_STRENGTH_COMPONENTS, StrengthSummary

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def reset_activity_cache():
    _reset_activity_touch_cache()
    yield
    _reset_activity_touch_cache()


def test_touch_real_manor_activity_throttles_and_skips_bots_and_staff(manor_factory, django_user_model) -> None:
    now = timezone.now()
    stale_time = now - timedelta(days=45)

    real_manor, real_user = manor_factory(username="activity_real_user")
    Manor.objects.filter(pk=real_manor.pk).update(last_active_at=stale_time)

    bot_manor, bot_user = manor_factory(username="activity_bot_user")
    Manor.objects.filter(pk=bot_manor.pk).update(last_active_at=stale_time)
    BotProfile.objects.create(
        manor=bot_manor,
        state=BotProfile.State.ACTIVE,
        prestige_band="newbie",
        growth_seed=1,
        next_growth_at=now,
        abandon_at=now + timedelta(days=30),
        retire_at=now + timedelta(days=60),
    )

    staff_user = django_user_model.objects.create_user(username="activity_staff_user", password="pass", is_staff=True)
    staff_manor = Manor.objects.get(user=staff_user)
    Manor.objects.filter(pk=staff_manor.pk).update(last_active_at=stale_time)

    # 首次节流触达应刷新真实玩家，忽略虚拟玩家与管理员
    assert touch_real_manor_activity(real_user, throttled=True, now=now) is True
    assert touch_real_manor_activity(bot_user, throttled=True, now=now) is False
    assert touch_real_manor_activity(staff_user, throttled=True, now=now) is False

    real_manor.refresh_from_db()
    bot_manor.refresh_from_db()
    staff_manor.refresh_from_db()
    assert real_manor.last_active_at == now
    assert bot_manor.last_active_at == stale_time
    assert staff_manor.last_active_at == stale_time

    # 节流窗口内重复调用不再写库
    later = now + timedelta(seconds=MANOR_ACTIVITY_TOUCH_INTERVAL_SECONDS // 2)
    assert touch_real_manor_activity(real_user, throttled=True, now=later) is False
    real_manor.refresh_from_db()
    assert real_manor.last_active_at == now

    # 超过节流窗口后再次推进
    after_window = now + timedelta(seconds=MANOR_ACTIVITY_TOUCH_INTERVAL_SECONDS + 5)
    assert touch_real_manor_activity(real_user, throttled=True, now=after_window) is True
    real_manor.refresh_from_db()
    assert real_manor.last_active_at == after_window

    # 显式登录信号（非节流）应立即刷新
    from django.test import Client

    client = Client()
    Manor.objects.filter(pk=real_manor.pk).update(last_active_at=stale_time)
    client.force_login(real_user)
    real_manor.refresh_from_db()
    assert real_manor.last_active_at > stale_time

    even_later = after_window + timedelta(seconds=30)
    assert touch_real_manor_activity(real_user, throttled=False, now=even_later) is True
    real_manor.refresh_from_db()
    assert real_manor.last_active_at == even_later


def test_online_presence_middleware_touches_manor_and_tolerates_db_errors(manor_factory, monkeypatch) -> None:
    now = timezone.now()
    stale_time = now - timedelta(days=20)
    manor, user = manor_factory(username="activity_mw_user")
    Manor.objects.filter(pk=manor.pk).update(last_active_at=stale_time)

    monkeypatch.setattr("core.middleware.online_presence.refresh_online_presence_from_request", lambda _u: None)
    request = RequestFactory().get("/")
    request.user = user
    OnlinePresenceMiddleware(lambda _req: "ok")(request)

    manor.refresh_from_db()
    assert manor.last_active_at > stale_time

    # 模拟数据库瞬时异常时绝不阻断 HTTP 请求
    _reset_activity_touch_cache()
    monkeypatch.setattr(
        "gameplay.services.manor.activity.Manor.objects.filter",
        lambda *_a, **_kw: (_ for _ in ()).throw(OperationalError("db busy")),
    )
    assert OnlinePresenceMiddleware(lambda _req: "ok")(request) == "ok"


def test_growth_control_collect_filters_zero_strength_zombie_manors(manor_factory, monkeypatch) -> None:
    now = timezone.now()
    zero_manor, _ = manor_factory(username="gc_zero_manor")
    active_manor, _ = manor_factory(username="gc_active_manor")
    Manor.objects.filter(pk=zero_manor.pk).update(region="north", prestige=0, last_active_at=now)
    Manor.objects.filter(pk=active_manor.pk).update(region="north", prestige=260000, last_active_at=now)

    zero_components = {key: 0.0 for key in CANONICAL_STRENGTH_COMPONENTS}
    pos_components = {key: 50.0 for key in CANONICAL_STRENGTH_COMPONENTS}

    monkeypatch.setattr(
        "gameplay.services.virtual_player_core.growth_control.load_manor_strength_summaries",
        lambda *, manor_ids: {
            zero_manor.id: StrengthSummary(composite=0.0, components=zero_components),
            active_manor.id: StrengthSummary(composite=120000.0, components=pos_components),
        },
    )

    samples = collect_real_player_growth_samples(now=now)
    assert len(samples) == 1
    assert samples[0].prestige_band == "mythic"
    assert samples[0].strength == 120000


def test_migration_0296_backfills_real_manors_idempotently(manor_factory) -> None:
    now = timezone.now()
    old_created = now - timedelta(days=90)
    recent_login = now - timedelta(hours=3)

    real_stale, user_stale = manor_factory(username="mig296_stale")
    user_stale.last_login = recent_login
    user_stale.save(update_fields=["last_login"])
    Manor.objects.filter(pk=real_stale.pk).update(last_active_at=old_created)

    real_fresh, user_fresh = manor_factory(username="mig296_fresh")
    user_fresh.last_login = now - timedelta(days=2)
    user_fresh.save(update_fields=["last_login"])
    Manor.objects.filter(pk=real_fresh.pk).update(last_active_at=now)

    bot_manor, bot_user = manor_factory(username="mig296_bot")
    bot_user.last_login = recent_login
    bot_user.save(update_fields=["last_login"])
    Manor.objects.filter(pk=bot_manor.pk).update(last_active_at=old_created)
    BotProfile.objects.create(
        manor=bot_manor,
        state=BotProfile.State.ACTIVE,
        prestige_band="newbie",
        growth_seed=2,
        next_growth_at=now,
        abandon_at=now + timedelta(days=30),
        retire_at=now + timedelta(days=60),
    )

    mig = import_module("gameplay.migrations.0296_backfill_real_manor_last_active_at")
    for _ in range(2):
        mig.backfill_real_manor_last_active_at(apps, SimpleNamespace(connection=connection))
        real_stale.refresh_from_db()
        real_fresh.refresh_from_db()
        bot_manor.refresh_from_db()
        assert real_stale.last_active_at == recent_login
        assert real_fresh.last_active_at == now
        assert bot_manor.last_active_at == old_created
