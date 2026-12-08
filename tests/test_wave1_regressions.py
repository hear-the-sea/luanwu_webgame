"""Wave 1 正确性、并发与边界治理回归测试。"""

from __future__ import annotations

import logging
import signal
from types import SimpleNamespace

import pytest
from django.db import ProgrammingError
from django.http import HttpResponse
from django.test import RequestFactory, override_settings
from redis.exceptions import RedisError

from battle_debugger.config import ConfigLoader
from battle_debugger.simulator import patch_battle_params
from battle_debugger.views import simulate
from core.worker_liveness import RedisConsumerSupervisor
from gameplay.services.arena import core as arena_core
from gameplay.services.arena import wheel_core
from trade.services import market_expiration


def test_worker_liveness_recover_logs_warning_on_redis_error(monkeypatch, caplog):
    sup = RedisConsumerSupervisor.__new__(RedisConsumerSupervisor)
    sup.detector = SimpleNamespace(last_progress=0.0)
    sup.stopped = SimpleNamespace(wait=lambda _timeout: False)
    sup.shutdown_grace = 0.01
    sup._busy = lambda: False

    def fail_backlog():
        raise RedisError("redis unreachable")

    sup._backlog = fail_backlog
    killed: list[int] = []
    monkeypatch.setattr("core.worker_liveness.os.kill", lambda _pid, sig: killed.append(sig))

    with caplog.at_level(logging.WARNING, logger="core.worker_liveness"):
        sup._recover(5)

    assert killed == [signal.SIGTERM]
    assert any("could not re-verify backlog" in record.getMessage() for record in caplog.records)


def test_worker_liveness_recover_does_not_swallow_programming_bug(monkeypatch):
    sup = RedisConsumerSupervisor.__new__(RedisConsumerSupervisor)
    sup.detector = SimpleNamespace(last_progress=0.0)
    sup.stopped = SimpleNamespace(wait=lambda _timeout: False)
    sup.shutdown_grace = 0.01
    sup._busy = lambda: False
    sup._backlog = lambda: (_ for _ in ()).throw(RuntimeError("unexpected bug"))
    monkeypatch.setattr("core.worker_liveness.os.kill", lambda _pid, _sig: None)

    with pytest.raises(RuntimeError, match="unexpected bug"):
        sup._recover(5)


def test_market_expiration_reraises_programming_error(monkeypatch):
    from contextlib import nullcontext

    monkeypatch.setattr("trade.services.market_expiration.transaction.atomic", nullcontext)

    class _BrokenManager:
        def select_for_update(self, **_kwargs):
            return self

        def filter(self, **_kwargs):
            return self

        def first(self):
            raise ProgrammingError("schema broken")

    class _FakeListingModel:
        class Status:
            ACTIVE = "active"
            EXPIRED = "expired"

        objects = _BrokenManager()

    class _FakeQuerySet:
        def filter(self, **_kwargs):
            return self

        def order_by(self, *_args):
            return self

        def values_list(self, *_args, **_kwargs):
            return [1]

    with pytest.raises(ProgrammingError, match="schema broken"):
        market_expiration.expire_listings_queryset(
            _FakeQuerySet(),
            "测试挂单",
            manor_model=SimpleNamespace(),
            market_listing_model=_FakeListingModel,
            return_inventory_func=lambda **_kwargs: None,
            create_message_func=lambda **_kwargs: None,
            notify_user_func=lambda *_args, **_kwargs: None,
            logger=logging.getLogger(__name__),
            schedule_market_stats_cache_invalidation=lambda: None,
        )


@pytest.mark.django_db
def test_battle_debugger_simulate_post_applies_tunable_param_overrides(django_user_model, monkeypatch):
    user = django_user_model.objects.create_user(username="debugger-wave1-post", password="pass", is_staff=True)
    request = RequestFactory().post(
        "/battle-debugger/simulate/",
        {"preset": "balanced", "repeat": "1", "param_crit_chance": "0.25"},
    )
    request.user = user
    captured_configs = []

    class _FakeSimulator:
        def __init__(self, config):
            captured_configs.append(config)

        def run_battle(self, seed=None):
            return {"winner": "attacker", "rounds": []}

    monkeypatch.setattr("battle_debugger.views.BattleSimulator", _FakeSimulator)
    monkeypatch.setattr("battle_debugger.views._validate_config_or_raise", lambda _loader, _config: None)
    monkeypatch.setattr("battle_debugger.views.redirect", lambda *_args, **_kwargs: HttpResponse(status=302))

    with override_settings(DEBUG=True):
        response = simulate(request)

    assert response.status_code == 302
    assert len(captured_configs) == 1
    assert captured_configs[0].tunable_params["crit_chance"] == pytest.approx(0.25)


def test_battle_debugger_patch_targets_real_simulation_modules():
    import battle.simulation.damage_calculation as damage_calculation
    import battle.simulation.target_selection as target_selection

    orig_crit = damage_calculation.BASE_CRIT_CHANCE
    orig_counter = damage_calculation.COUNTER_DAMAGE_MULTIPLIER
    orig_priority = target_selection.PRIORITY_TARGET_WEIGHT

    with patch_battle_params(
        {
            "crit_chance": 0.42,
            "counter_multiplier": 0.88,
            "priority_target_weight": 5.5,
        }
    ):
        assert damage_calculation.BASE_CRIT_CHANCE == pytest.approx(0.42)
        assert damage_calculation.COUNTER_DAMAGE_MULTIPLIER == pytest.approx(0.88)
        assert target_selection.PRIORITY_TARGET_WEIGHT == pytest.approx(5.5)

    assert damage_calculation.BASE_CRIT_CHANCE == orig_crit
    assert damage_calculation.COUNTER_DAMAGE_MULTIPLIER == orig_counter
    assert target_selection.PRIORITY_TARGET_WEIGHT == orig_priority


@pytest.mark.django_db
def test_battle_debugger_all_presets_load_valid_guest_keys():
    loader = ConfigLoader()
    preset_names = loader.list_presets()
    assert len(preset_names) >= 6
    for preset_name in preset_names:
        config = loader.load_preset(preset_name)
        for guest in (*config.attacker.guests, *config.defender.guests):
            assert not guest.template.startswith("special_hero_")
            assert guest.template != "hero_zhao_yun"


@pytest.mark.django_db
def test_wheel_core_reads_reloaded_arena_registration_cost(manor_factory, monkeypatch):
    from tests.arena_services.support import create_guest, create_guest_template

    manor, _user = manor_factory(username="wheel_hot_reload_cost")
    monkeypatch.setattr(arena_core, "ARENA_REGISTRATION_SILVER_COST", 7777)
    manor.silver = 10000
    manor.save(update_fields=["silver"])
    template = create_guest_template("wheel_hot_reload_guest")
    guests = [create_guest(manor, template, str(index)) for index in range(10)]

    wheel_core.register_arena_wheel_entry(manor, [guest.pk for guest in guests])
    manor.refresh_from_db()
    assert manor.silver == 10000 - 7777
