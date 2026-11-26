from __future__ import annotations

from contextlib import contextmanager
from datetime import timedelta

import pytest
from django.utils import timezone

from gameplay.models import BotProfile, BotRuntimeRoutingState, Manor
from gameplay.services.virtual_player_core import population_runtime
from gameplay.services.virtual_player_core.safety_metrics import record_safety_heartbeat

pytestmark = pytest.mark.django_db


@contextmanager
def _owned_population():
    yield lambda: None


def _activate_v2_routing(now) -> None:
    record_safety_heartbeat("safety_monitor", now=now)
    BotRuntimeRoutingState.objects.update_or_create(
        key=BotRuntimeRoutingState.GLOBAL_KEY,
        defaults={
            "bootstrap_mode": BotRuntimeRoutingState.BootstrapMode.V2_ACTIVE,
            "maintenance_mode": BotRuntimeRoutingState.MaintenanceMode.V2_ACTIVE,
        },
    )


def _make_v2_bot(django_user_model, *, username: str, region: str, target_band: str, current_band: str, now):
    user = django_user_model.objects.create_user(username=username, password="pass")
    manor = Manor.objects.get(user=user)
    Manor.objects.filter(pk=manor.pk).update(region=region, prestige=5000, last_active_at=now)
    return BotProfile.objects.create(
        manor=manor,
        state=BotProfile.State.ACTIVE,
        engine_version=2,
        policy_version=2,
        rng_version=1,
        plan_schema_version=1,
        policy_checksum="a" * 64,
        last_strength_increase_at=now,
        v2_enrolled_at=now,
        prestige_band=target_band,
        target_prestige_band=target_band,
        current_prestige_band=current_band,
        growth_seed=manor.id,
        next_growth_at=now,
        abandon_at=now + timedelta(days=30),
        retire_at=now + timedelta(days=60),
    )


def test_v2_population_roll_retires_excess_low_band_bots_to_free_cap_for_high_bands(
    django_user_model,
    monkeypatch,
) -> None:
    now = timezone.now()
    _activate_v2_routing(now)

    # 在 north/mythic 放 2 名真实活跃玩家（需求目标应分配给 mythic），而 north/middle 塞 14 个超配虚拟玩家
    for idx in range(2):
        real_user = django_user_model.objects.create_user(username=f"real_mythic_{idx}", password="pass")
        Manor.objects.filter(user=real_user).update(region="north", prestige=300000, last_active_at=now)

    bots = [
        _make_v2_bot(
            django_user_model,
            username=f"excess_middle_{idx}",
            region="north",
            target_band="middle",
            current_band="middle",
            now=now - timedelta(hours=20 - idx),
        )
        for idx in range(14)
    ]
    protected_bot = bots[0]

    monkeypatch.setattr(population_runtime, "_population_ownership", _owned_population)
    monkeypatch.setattr(
        population_runtime,
        "_arena_protected_bot_manor_ids",
        lambda: {protected_bot.manor_id},
    )

    config = population_runtime._v2_population_runtime_config()
    retired = population_runtime._retire_excess_v2_population_cells(
        config=config,
        now=now,
        max_retire=6,
    )

    # 受 max_retire=6 有界限制，本轮平滑退役 6 名非受保护超配号，受竞技场保护的号绝不退役
    assert retired == 6
    protected_bot.refresh_from_db()
    assert protected_bot.state == BotProfile.State.ACTIVE
    assert BotProfile.objects.filter(state=BotProfile.State.RETIRED).count() == 6
    assert BotProfile.objects.filter(state=BotProfile.State.ACTIVE).count() == 8
