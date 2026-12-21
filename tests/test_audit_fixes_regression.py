"""全仓深度审查修复回归测试（覆盖 P0/P1/P2 全部关键缺陷）。"""

from __future__ import annotations

import asyncio
from datetime import timedelta
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
import yaml
from channels.generic.websocket import AsyncJsonWebsocketConsumer
from django.core.files.storage import default_storage
from django.core.management import call_command
from django.http import HttpResponse
from django.test import RequestFactory
from django.utils import timezone
from PIL import Image

from accounts.views import _client_ip_rate_limit_identifier
from battle.combatants_pkg.guest_builder import _serialize_override_skills
from battle.models import TroopTemplate
from battle.modifier_lifecycle import refresh_modifier_projections
from battle.passive_effects import apply_effect
from core.middleware.request_id import RequestIDMiddleware
from core.utils.image_utils import convert_image_content_to_webp, normalize_webp_stem
from core.utils.network import get_asgi_client_ip
from gameplay.constants import PVPConstants
from gameplay.models import InventoryItem, ItemTemplate, MissionRun, MissionTemplate, PlayerTroop, ScoutRecord
from gameplay.services.manor.core import ensure_manor
from gameplay.services.missions_impl.finalization_helpers import return_attacker_troops_after_mission
from gameplay.services.missions_impl.retreat_command import request_retreat
from gameplay.services.raid.scout import finalize_scout_return
from guests.models import Skill
from guilds.models import GuildBlueprintRewardClaim, GuildMember
from guilds.services import guild as guild_service
from guilds.services import member as member_service
from guilds.services.weekly_boss import (
    execute_weekly_boss_attack,
    get_or_create_active_weekly_boss_cycle,
    get_or_create_guild_weekly_boss_instance,
)
from trade.services import market_service
from websocket.consumers.session_guard import SingleSessionWebSocketMixin

PROJECT_ROOT = Path(__file__).resolve().parents[1]


def _make_png_bytes(size: tuple[int, int] = (32, 32), color=(10, 120, 200, 128)) -> bytes:
    buf = BytesIO()
    Image.new("RGBA", size, color).save(buf, format="PNG")
    return buf.getvalue()


def test_docker_compose_does_not_nest_entrypoint_and_uvicorn_disables_wildcard_proxy_headers():
    dockerfile = (PROJECT_ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert "--proxy-headers" not in dockerfile
    assert "--forwarded-allow-ips" not in dockerfile

    for compose_name in ("docker-compose.prod.yml", "docker-compose.yml"):
        compose = yaml.safe_load((PROJECT_ROOT / compose_name).read_text(encoding="utf-8"))
        for service_name, service in compose["services"].items():
            cmd = service.get("command")
            if isinstance(cmd, list):
                assert "/app/docker/entrypoint.sh" not in cmd, f"{compose_name}:{service_name} nests entrypoint"
                assert "--proxy-headers" not in cmd
                assert "--forwarded-allow-ips" not in cmd

    prod = yaml.safe_load((PROJECT_ROOT / "docker-compose.prod.yml").read_text(encoding="utf-8"))
    assert prod["services"]["web"]["stop_grace_period"] == "70s"
    assert prod["services"]["worker"]["stop_grace_period"] == "30s"

    dockerignore = (PROJECT_ROOT / ".dockerignore").read_text(encoding="utf-8").splitlines()
    for required_pattern in (".env.*", ".aws/", ".local_state/", "test-results/"):
        assert required_pattern in dockerignore


def test_get_asgi_client_ip_merges_multiple_x_forwarded_for_headers(settings):
    settings.TRUSTED_PROXY_IPS = ["172.16.0.0/12"]
    scope = {
        "client": ("172.18.0.4", 12345),
        "headers": [
            (b"x-forwarded-for", b"198.51.100.99"),
            (b"x-forwarded-for", b"203.0.113.8"),
        ],
    }
    assert get_asgi_client_ip(scope, trust_proxy=True) == "203.0.113.8"


def test_request_id_middleware_rejects_trailing_newline_without_bad_header_error():
    middleware = RequestIDMiddleware(lambda req: HttpResponse("ok"))
    request = RequestFactory().get("/", HTTP_X_REQUEST_ID="abc123\n")
    response = middleware(request)
    assert response.status_code == 200
    assert response["X-Request-ID"] != "abc123\n"
    assert "\n" not in response["X-Request-ID"]


def test_account_ip_rate_limit_identifier_ignores_authenticated_user(settings):
    settings.TRUSTED_PROXY_IPS = []
    request = RequestFactory().post("/accounts/register/", REMOTE_ADDR="203.0.113.42")
    request.user = SimpleNamespace(is_authenticated=True, pk=999)
    assert _client_ip_rate_limit_identifier(request) == "ip:203.0.113.42"


def test_passive_heal_ratio_does_not_resurrect_dead_unit_and_zero_multiplier_is_preserved():
    dead = SimpleNamespace(side="attacker", name="阵亡单位", hp=0, max_hp=1000, battle_state={}, battle_modifiers={})
    events: list[dict] = []
    apply_effect(
        {"type": "heal_ratio", "value": 0.5, "max_hp_based": True, "target_scope": "self", "log": True},
        {"actor": dead, "event_sink": events, "timing": "action_end", "skill_key": "test_heal"},
    )
    assert dead.hp == 0
    assert events == []

    modifiers = {"incoming_damage_multiplier_sources": {"immunity": 0.0, "other": 0.8}}
    refresh_modifier_projections(modifiers)
    assert modifiers["incoming_damage_multiplier"] == 0.0


@pytest.mark.django_db
def test_override_skill_serialization_preserves_declared_order():
    Skill.objects.create(key="z_skill_order_test", name="Z技", base_power=10)
    Skill.objects.create(key="a_skill_order_test", name="A技", base_power=10)
    guest = SimpleNamespace(pk=1)
    serialized = _serialize_override_skills(guest, ["z_skill_order_test", "a_skill_order_test"])
    assert [item["key"] for item in serialized] == ["z_skill_order_test", "a_skill_order_test"]


def test_normalize_webp_stem_and_transparent_webp_passthrough():
    assert normalize_webp_stem("foo.png.webp") == "foo"
    assert normalize_webp_stem("bar.gif.webp") == "bar"
    assert normalize_webp_stem("dup.webp.webp") == "dup"
    assert normalize_webp_stem("sword.png") == "sword"

    buf = BytesIO()
    Image.new("RGBA", (64, 64), (10, 20, 30, 128)).save(buf, format="WEBP", quality=85)
    original_bytes = buf.getvalue()
    converted, out_name = convert_image_content_to_webp(BytesIO(original_bytes), "icon.png.webp", max_size=(128, 128))
    assert out_name == "icon.webp"
    assert converted.read() == original_bytes


@pytest.mark.django_db
def test_load_item_templates_reuses_canonical_webp_and_honors_skip_images(tmp_path: Path, settings):
    img_dir = tmp_path / "data" / "images" / "items"
    img_dir.mkdir(parents=True)
    (img_dir / "shared_icon.png").write_bytes(_make_png_bytes())
    yaml_path = tmp_path / "items.yaml"
    yaml_path.write_text(
        """
items:
  - key: dup_item_a
    name: 测试道具A
    image: shared_icon.png
    effect_type: none
  - key: dup_item_b
    name: 测试道具B
    image: shared_icon.png
    effect_type: none
""".strip(),
        encoding="utf-8",
    )
    settings.BASE_DIR = tmp_path

    call_command("load_item_templates", file=str(yaml_path), skip_images=True, verbosity=0)
    assert not ItemTemplate.objects.get(key="dup_item_a").image

    call_command("load_item_templates", file=str(yaml_path), verbosity=0)
    call_command("load_item_templates", file=str(yaml_path), verbosity=0)

    item_a = ItemTemplate.objects.get(key="dup_item_a")
    item_b = ItemTemplate.objects.get(key="dup_item_b")
    assert item_a.image.name == "items/shared_icon.webp"
    assert item_b.image.name == "items/shared_icon.webp"
    assert list((Path(settings.MEDIA_ROOT) / "items").iterdir()) == [
        Path(settings.MEDIA_ROOT) / "items" / "shared_icon.webp"
    ]
    assert default_storage.exists("items/shared_icon.webp")


@pytest.mark.django_db
def test_mission_retreat_clears_pregenerated_report_and_returns_full_troops(django_user_model, monkeypatch):
    from battle.models import BattleReport

    user = django_user_model.objects.create_user(username="retreat_full_troops_user", password="pass12345")
    manor = ensure_manor(user)
    mission = MissionTemplate.objects.create(
        key="retreat_full_troops_mission",
        name="撤退测试任务",
        is_defense=False,
        base_travel_time=600,
    )
    now = timezone.now()
    report = BattleReport.objects.create(
        manor=manor,
        opponent_name="测试守军",
        winner="defender",
        starts_at=now,
        completed_at=now,
    )
    run = MissionRun.objects.create(
        manor=manor,
        mission=mission,
        status=MissionRun.Status.ACTIVE,
        started_at=timezone.now() - timedelta(seconds=60),
        travel_time=600,
        return_at=timezone.now() + timedelta(seconds=1140),
        troop_loadout={"archer": 50},
        battle_report=report,
    )

    request_retreat(run, mission_run_model=MissionRun, schedule_mission_completion=lambda _r: None)
    run.refresh_from_db()
    assert run.is_retreating is True
    assert run.battle_report_id is None

    returned_calls: list[tuple] = []
    monkeypatch.setattr(
        "gameplay.services.recruitment.troops._return_surviving_troops_batch",
        lambda m, loadout, rpt=None: returned_calls.append((m.pk, dict(loadout), rpt)),
    )
    # 即使调用方传入了旧 report 对象，撤退仍必须全额归还（rpt=None）。
    return_attacker_troops_after_mission(run, report, logger=MagicMock())
    assert returned_calls == [(manor.pk, {"archer": 50}, None)]


@pytest.mark.django_db
def test_scout_return_succeeds_even_when_manor_troop_capacity_is_full(django_user_model):
    attacker_user = django_user_model.objects.create_user(username="scout_full_cap_att", password="pass12345")
    defender_user = django_user_model.objects.create_user(username="scout_full_cap_def", password="pass12345")
    attacker = ensure_manor(attacker_user)
    defender = ensure_manor(defender_user)
    scout_tpl, _ = TroopTemplate.objects.get_or_create(key=PVPConstants.SCOUT_TROOP_KEY, defaults={"name": "探子"})
    PlayerTroop.objects.update_or_create(
        manor=attacker,
        troop_template=scout_tpl,
        defaults={"count": 999_999},
    )
    now = timezone.now()
    record = ScoutRecord.objects.create(
        attacker=attacker,
        defender=defender,
        status=ScoutRecord.Status.RETURNING,
        is_success=True,
        scout_cost=10,
        started_at=now - timedelta(minutes=2),
        complete_at=now - timedelta(minutes=1),
        return_at=now - timedelta(seconds=5),
    )

    finalize_scout_return(record, now=now)
    record.refresh_from_db()
    assert record.status == ScoutRecord.Status.SUCCESS
    assert PlayerTroop.objects.get(manor=attacker, troop_template=scout_tpl).count == 1_000_009


@pytest.mark.django_db
def test_create_guild_preserves_blueprint_claims_across_recreation(django_user_model):
    user = django_user_model.objects.create_user(username="guild_bp_preserve_user", password="pass12345")
    manor = ensure_manor(user)
    gold_tpl, _ = ItemTemplate.objects.get_or_create(
        key="gold_bar", defaults={"name": "金条", "effect_type": "currency"}
    )
    InventoryItem.objects.update_or_create(manor=manor, template=gold_tpl, defaults={"quantity": 200})

    guild_a = guild_service.create_guild(user, "留存测试帮A")
    member_a = GuildMember.objects.get(user=user)
    claim = GuildBlueprintRewardClaim.objects.create(member=member_a, blueprint_key="bp_test", rarity="blue")

    guild_service.disband_guild(guild_a, user)
    from guilds import constants as guild_constants
    from guilds.models import GuildMembershipHistory

    GuildMembershipHistory.objects.filter(user=user).update(
        left_at=timezone.now() - timedelta(seconds=guild_constants.GUILD_REJOIN_COOLDOWN_SECONDS + 60)
    )
    guild_b = guild_service.create_guild(user, "留存测试帮B")
    assert guild_b.is_active is True
    assert GuildBlueprintRewardClaim.objects.filter(pk=claim.pk).exists()
    assert GuildMember.objects.get(user=user).pk == member_a.pk


@pytest.mark.django_db
def test_weekly_boss_daily_limit_cannot_be_bypassed_by_switching_guilds(django_user_model):
    from guests.models import Guest, GuestStatus, GuestTemplate
    from guilds.models import GuildWeeklyBossAttack

    leader_a = django_user_model.objects.create_user(username="wb_hop_leader_a", password="pass12345")
    leader_b = django_user_model.objects.create_user(username="wb_hop_leader_b", password="pass12345")
    hopper = django_user_model.objects.create_user(username="wb_hop_player", password="pass12345")
    gold_tpl, _ = ItemTemplate.objects.get_or_create(
        key="gold_bar", defaults={"name": "金条", "effect_type": "currency"}
    )
    for u in (leader_a, leader_b, hopper):
        m = ensure_manor(u)
        InventoryItem.objects.update_or_create(manor=m, template=gold_tpl, defaults={"quantity": 200})

    guild_a = guild_service.create_guild(leader_a, "周常防刷帮A")
    guild_b = guild_service.create_guild(leader_b, "周常防刷帮B")
    app_a = member_service.apply_to_guild(hopper, guild_a, "")
    member_service.approve_application(app_a, leader_a)
    member_a = GuildMember.objects.get(user=hopper)

    tpl, _ = GuestTemplate.objects.get_or_create(
        key="wb_hop_guest_tpl", defaults={"name": "测试门客", "rarity": "green"}
    )
    guest = Guest.objects.create(manor=hopper.manor, template=tpl, status=GuestStatus.IDLE, current_hp=500)

    now = timezone.now()
    get_or_create_active_weekly_boss_cycle(now=now)
    inst_a = get_or_create_guild_weekly_boss_instance(guild_a, now=now)
    today = timezone.localdate(now)
    for _ in range(2):
        GuildWeeklyBossAttack.objects.create(
            instance=inst_a,
            manor=hopper.manor,
            user=hopper,
            attack_date=today,
            stage_number=1,
            guest_ids=[guest.pk],
            damage_dealt=100,
        )

    member_service.leave_guild(member_a)
    from guilds import constants as guild_constants
    from guilds.models import GuildMembershipHistory

    GuildMembershipHistory.objects.filter(user=hopper).update(
        left_at=timezone.now() - timedelta(seconds=guild_constants.GUILD_REJOIN_COOLDOWN_SECONDS + 60)
    )
    app_b = member_service.apply_to_guild(hopper, guild_b, "")
    member_service.approve_application(app_b, leader_b)
    member_b = GuildMember.objects.get(user=hopper)

    from core.exceptions import GuildValidationError

    with pytest.raises(GuildValidationError, match="今日讨伐次数已达上限"):
        execute_weekly_boss_attack(member=member_b, guest_ids=[guest.pk], now=now)


def test_websocket_mixin_handles_malformed_json_and_releases_slot_on_receive_error():
    class _TestConsumer(SingleSessionWebSocketMixin, AsyncJsonWebsocketConsumer):
        async def receive_json(self, content, **kwargs):
            if content.get("value_bug"):
                raise ValueError("internal business bug must not be swallowed")
            if content.get("crash"):
                raise RuntimeError("boom during receive")

    async def _run():
        consumer = _TestConsumer()
        consumer.scope = {"user": SimpleNamespace(id=7, is_authenticated=True), "path": "/ws/test/"}
        consumer.channel_name = "test.chan.1"
        consumer.send_json = AsyncMock()
        consumer._guard_single_session = AsyncMock(return_value=True)
        consumer._connection_slot_acquired = True
        consumer._connection_slot_worker_id = "worker-1"
        consumer._release_connection_slot_backend = AsyncMock()
        heartbeat = asyncio.create_task(asyncio.sleep(3600))
        consumer._connection_slot_heartbeat_task = heartbeat

        # 畸形 JSON 帧：优雅回复错误且不崩溃、不断开槽位
        await consumer.receive(text_data="{bad json")
        consumer.send_json.assert_awaited_once()
        assert not heartbeat.cancelled()

        # receive_json 内部抛出 ValueError 不得被误判为畸形 JSON 吞掉
        with pytest.raises(ValueError, match="internal business bug must not be swallowed"):
            await consumer.receive(text_data='{"value_bug": true}')
        assert consumer.send_json.await_count == 1

        # 消息处理中抛出未捕获异常：必须释放连接槽位并取消心跳任务
        with pytest.raises(RuntimeError, match="boom during receive"):
            await consumer.dispatch({"type": "websocket.receive", "text": '{"crash": true}'})

        assert heartbeat.cancelled()
        consumer._release_connection_slot_backend.assert_awaited_once_with(7, "test.chan.1", "worker-1")

    asyncio.run(_run())


def test_market_purchase_tax_uses_ceiling_to_prevent_micro_purchase_evasion(monkeypatch):
    from contextlib import nullcontext

    from trade.models import MarketListing

    monkeypatch.setattr("trade.services.market_service.transaction.atomic", nullcontext)
    monkeypatch.setattr("trade.services.market_service.TRANSACTION_TAX_RATE", 0.10)
    captured_tx: list[dict] = []
    for unit_price, expected_tax in ((1, 1), (9, 1), (10, 1), (11, 2)):
        captured_tx.clear()
        listing = SimpleNamespace(
            id=1,
            status=MarketListing.Status.ACTIVE,
            is_expired=False,
            expires_at=timezone.now() + timedelta(hours=1),
            seller_id=2,
            quantity=10,
            unit_price=unit_price,
            total_price=unit_price * 10,
            item_template_id=10,
            item_template=SimpleNamespace(key="copper_ore", name="铜矿"),
            save=MagicMock(),
        )
        listing_qs = MagicMock()
        listing_qs.select_for_update.return_value.filter.return_value.first.return_value = listing
        listing_model = SimpleNamespace(objects=listing_qs, Status=MarketListing.Status)
        tx_model = SimpleNamespace(
            objects=SimpleNamespace(
                create=lambda **kw: captured_tx.append(kw) or SimpleNamespace(save=MagicMock(), **kw)
            )
        )
        buyer = SimpleNamespace(pk=1)
        seller = SimpleNamespace(pk=2)

        monkeypatch.setattr("trade.services.market_service.MarketListing", listing_model)
        monkeypatch.setattr("trade.services.market_service.MarketTransaction", tx_model)
        monkeypatch.setattr("trade.services.market_service._lock_purchase_parties", lambda _b, _s: (buyer, seller))
        monkeypatch.setattr("trade.services.market_service.validate_market_buy_or_list_access", lambda _m: None)
        monkeypatch.setattr("trade.services.market_service.pay_market_purchase", lambda *_a, **_k: None)
        monkeypatch.setattr(
            "trade.services.market_service.settle_market_sale_proceeds",
            lambda *_a, **kw: kw["silver_amount"],
        )
        monkeypatch.setattr("trade.services.market_service.grant_market_item_locked", lambda *_a, **_k: None)
        monkeypatch.setattr("trade.services.market_service._send_purchase_notifications", lambda **_k: (True, True))
        monkeypatch.setattr("trade.services.market_service._schedule_market_stats_cache_invalidation", lambda: None)
        monkeypatch.setattr(
            "trade.services.market_service._schedule_market_price_bounds_cache_invalidation", lambda _tpl_id: None
        )

        market_service.purchase_listing(buyer, 1, quantity=1)

        assert len(captured_tx) == 1
        assert captured_tx[0]["total_price"] == unit_price
        assert captured_tx[0]["tax_amount"] == expected_tax
        assert captured_tx[0]["seller_received"] == unit_price - expected_tax


@pytest.mark.django_db
def test_zero_conditional_unique_constraints_and_generated_lock_tokens_enforce_uniqueness(django_user_model):
    from django.apps import apps
    from django.db import IntegrityError, models, transaction

    from gameplay.models import ArenaRing, ArenaRingTenure, ArenaTournament

    remaining_partial = [
        (model._meta.label, constraint.name)
        for model in apps.get_models()
        for constraint in model._meta.constraints
        if isinstance(constraint, models.UniqueConstraint) and constraint.condition is not None
    ]
    assert remaining_partial == []

    ArenaTournament.objects.create(status=ArenaTournament.Status.RECRUITING)
    with pytest.raises(IntegrityError):
        with transaction.atomic():
            ArenaTournament.objects.create(status=ArenaTournament.Status.RECRUITING)
    # 非报名态允许并存多条记录（生成列为 NULL）
    ArenaTournament.objects.create(status=ArenaTournament.Status.COMPLETED)
    ArenaTournament.objects.create(status=ArenaTournament.Status.COMPLETED)

    user = django_user_model.objects.create_user(username="ring_token_uniq_user", password="pass12345")
    manor = ensure_manor(user)
    ring_a = ArenaRing.objects.create(key="ring_a_token", name="擂台甲")
    ring_b = ArenaRing.objects.create(key="ring_b_token", name="擂台乙")
    now = timezone.now()
    ArenaRingTenure.objects.create(
        ring=ring_a,
        manor=manor,
        started_at=now,
        ends_at=now + timedelta(hours=1),
        settled_at=now,
        ended_at=None,
        lineup_updated_at=now,
    )
    with pytest.raises(IntegrityError):
        with transaction.atomic():
            ArenaRingTenure.objects.create(
                ring=ring_b,
                manor=manor,
                started_at=now,
                ends_at=now + timedelta(hours=1),
                settled_at=now,
                ended_at=None,
                lineup_updated_at=now,
            )
    # 已结束占领记录允许同一庄园保存多条历史
    ArenaRingTenure.objects.create(
        ring=ring_b,
        manor=manor,
        started_at=now - timedelta(hours=2),
        ends_at=now - timedelta(hours=1),
        settled_at=now - timedelta(hours=1),
        ended_at=now - timedelta(hours=1),
        lineup_updated_at=now - timedelta(hours=2),
    )


@pytest.mark.django_db
def test_guild_exit_kick_disband_and_recreate_clear_contribution_and_donations_but_keep_exchange_count(
    django_user_model,
):
    leader = django_user_model.objects.create_user(username="exit_rule_leader", password="pass12345")
    kicked = django_user_model.objects.create_user(username="exit_rule_kicked", password="pass12345")
    gold_tpl, _ = ItemTemplate.objects.get_or_create(
        key="gold_bar", defaults={"name": "金条", "effect_type": "currency"}
    )
    for u in (leader, kicked):
        m = ensure_manor(u)
        InventoryItem.objects.update_or_create(manor=m, template=gold_tpl, defaults={"quantity": 200})

    guild = guild_service.create_guild(leader, "清零规则帮A")
    leader_member = GuildMember.objects.get(user=leader)
    GuildMember.objects.filter(pk=leader_member.pk).update(
        current_contribution=500,
        total_contribution=800,
        weekly_contribution=300,
        daily_donation_silver=1000,
        daily_donation_grain=2000,
        daily_donation_gold_bar=5,
        daily_exchange_count=3,
    )

    kicked_member = GuildMember.objects.create(
        guild=guild,
        user=kicked,
        position="member",
        is_active=True,
        current_contribution=400,
        total_contribution=600,
        weekly_contribution=200,
        daily_donation_silver=800,
        daily_donation_grain=900,
        daily_donation_gold_bar=2,
        daily_exchange_count=4,
    )
    member_service.kick_member(kicked_member, leader)
    kicked_member.refresh_from_db()
    assert kicked_member.is_active is False
    assert kicked_member.current_contribution == 0
    assert kicked_member.total_contribution == 0
    assert kicked_member.weekly_contribution == 0
    assert kicked_member.daily_donation_silver == 800
    assert kicked_member.daily_donation_grain == 900
    assert kicked_member.daily_donation_gold_bar == 2
    assert kicked_member.daily_exchange_count == 4

    guild_service.disband_guild(guild, leader)
    leader_member.refresh_from_db()
    assert leader_member.is_active is False
    assert leader_member.current_contribution == 0
    assert leader_member.daily_donation_silver == 1000
    assert leader_member.daily_exchange_count == 3

    from datetime import timedelta

    from django.utils import timezone

    from guilds.models import GuildMembershipHistory

    GuildMembershipHistory.objects.filter(user=leader).update(left_at=timezone.now() - timedelta(hours=25))
    guild_service.create_guild(leader, "清零规则帮B")
    leader_member.refresh_from_db()
    assert leader_member.is_active is True
    assert leader_member.current_contribution == 0
    assert leader_member.daily_donation_gold_bar == 5
    assert leader_member.daily_exchange_count == 3


@pytest.mark.django_db
def test_arena_trial_and_weekly_boss_get_paths_are_read_only_and_do_not_settle_due_cycles(django_user_model):
    from gameplay.models import ArenaTrialCycle
    from gameplay.selectors.arena.trial import get_arena_trial_page_context
    from guilds.models import GuildWeeklyBossCycle, GuildWeeklyBossInstance
    from guilds.views.weekly_boss import build_weekly_boss_page_context

    user = django_user_model.objects.create_user(username="readonly_cycle_user", password="pass12345")
    manor = ensure_manor(user)
    gold_tpl, _ = ItemTemplate.objects.get_or_create(
        key="gold_bar", defaults={"name": "金条", "effect_type": "currency"}
    )
    InventoryItem.objects.update_or_create(manor=manor, template=gold_tpl, defaults={"quantity": 200})
    guild_service.create_guild(user, "只读周期测试帮")
    member = GuildMember.objects.get(user=user)

    now = timezone.now()
    overdue_trial = ArenaTrialCycle.objects.create(
        cycle_key="2020-01-01",
        theme_key="overdue_theme",
        theme_name="历史到期主题",
        starts_at=now - timedelta(days=20),
        ends_at=now - timedelta(days=6),
        status=ArenaTrialCycle.Status.ACTIVE,
    )
    overdue_boss = GuildWeeklyBossCycle.objects.create(
        week_key="2020-W01",
        boss_key="overdue_boss",
        boss_name="历史到期首领",
        starts_at=now - timedelta(days=14),
        ends_at=now - timedelta(days=7),
        status=GuildWeeklyBossCycle.Status.ACTIVE,
    )

    trial_ctx = get_arena_trial_page_context(manor, now=now)
    assert trial_ctx["trial_cycle"].pk is None
    assert ArenaTrialCycle.objects.count() == 1
    overdue_trial.refresh_from_db()
    assert overdue_trial.status == ArenaTrialCycle.Status.ACTIVE

    boss_ctx = build_weekly_boss_page_context(member, now=now)
    assert boss_ctx["boss_cycle"].pk is None
    assert boss_ctx["boss_instance"].pk is None
    assert GuildWeeklyBossCycle.objects.count() == 1
    assert GuildWeeklyBossInstance.objects.count() == 0
    overdue_boss.refresh_from_db()
    assert overdue_boss.status == GuildWeeklyBossCycle.Status.ACTIVE


def test_virtual_player_maintenance_facade_exports_all_split_modules():
    from gameplay.services.virtual_player_core import (
        maintenance,
        maintenance_arena_acceleration,
        maintenance_arena_assignments,
        maintenance_candidate_helpers,
        maintenance_executor,
        maintenance_lifecycle,
        maintenance_models,
        maintenance_orchestration,
        maintenance_planner,
        maintenance_preconditions,
        maintenance_scheduled_cycles,
        maintenance_scheduler,
    )

    for module in (
        maintenance_models,
        maintenance_lifecycle,
        maintenance_preconditions,
        maintenance_arena_assignments,
        maintenance_candidate_helpers,
        maintenance_planner,
        maintenance_scheduled_cycles,
        maintenance_executor,
        maintenance_orchestration,
        maintenance_arena_acceleration,
        maintenance_scheduler,
    ):
        assert module is not None
    for name in maintenance.__all__:
        assert hasattr(maintenance, name), f"Missing facade export: {name}"


@pytest.mark.django_db
def test_dismiss_guest_rejects_injured_guest_still_in_active_mission(django_user_model):
    from core.exceptions import GuestNotIdleError
    from guests.models import Guest, GuestStatus, GuestTemplate
    from guests.services.roster import dismiss_guest

    user = django_user_model.objects.create_user(username="dismiss_occupied_user", password="pass12345")
    manor = ensure_manor(user)
    tpl, _ = GuestTemplate.objects.get_or_create(
        key="dismiss_occ_tpl", defaults={"name": "出征门客", "rarity": "green"}
    )
    guest = Guest.objects.create(manor=manor, template=tpl, status=GuestStatus.INJURED, current_hp=0)
    mission = MissionTemplate.objects.create(
        key="dismiss_occ_mission", name="出征占用测试", is_defense=False, base_travel_time=600
    )
    run = MissionRun.objects.create(
        manor=manor,
        mission=mission,
        status=MissionRun.Status.ACTIVE,
        started_at=timezone.now(),
        travel_time=600,
        return_at=timezone.now() + timedelta(seconds=1200),
    )
    run.guests.add(guest)

    with pytest.raises(GuestNotIdleError, match="仍在出征、个人任务或资源点占领中，无法辞退"):
        dismiss_guest(guest)
    assert Guest.objects.filter(pk=guest.pk).exists()


@pytest.mark.django_db
def test_scan_finalized_records_advances_cursor_past_blocked_head_records(django_user_model):
    import logging

    from gameplay.models import TroopRecruitment
    from gameplay.tasks._scheduled import scan_finalized_records

    now = timezone.now()
    manors = []
    for idx in range(4):
        user = django_user_model.objects.create_user(username=f"scan_cursor_u{idx}", password="pass12345")
        manor = ensure_manor(user)
        manors.append(manor)
        TroopRecruitment.objects.create(
            manor=manor,
            troop_key="archer",
            troop_name="弓箭手",
            quantity=10,
            base_duration=60,
            actual_duration=60,
            status=TroopRecruitment.Status.RECRUITING,
            complete_at=now - timedelta(minutes=10 - idx),
        )

    all_ids = list(
        TroopRecruitment.objects.filter(manor__in=manors).order_by("complete_at", "id").values_list("id", flat=True)
    )
    blocked_ids = set(all_ids[:2])
    visited: list[int] = []

    def _finalize(rec):
        visited.append(rec.id)
        return rec.id not in blocked_ids

    qs = TroopRecruitment.objects.filter(manor__in=manors, status=TroopRecruitment.Status.RECRUITING)
    # 批大小 limit=2 时，前 2 条全部阻塞；游标分页应越过前 2 条继续完成后续 2 条，不再头部饿死。
    completed = scan_finalized_records(
        qs,
        limit=2,
        finalize=_finalize,
        logger=logging.getLogger(__name__),
        error_message="err %s: %s",
        expected_exceptions=(),
    )
    assert completed == 2
    assert visited == all_ids


@pytest.mark.django_db
def test_guild_with_leader_eliminates_n_plus_one_queries(django_user_model):
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    from guilds.models import Guild

    gold_tpl, _ = ItemTemplate.objects.get_or_create(
        key="gold_bar", defaults={"name": "金条", "effect_type": "currency"}
    )
    for idx in range(5):
        u = django_user_model.objects.create_user(username=f"guild_n1_leader_{idx}", password="pass12345")
        m = ensure_manor(u)
        InventoryItem.objects.update_or_create(manor=m, template=gold_tpl, defaults={"quantity": 200})
        guild_service.create_guild(u, f"预加载帮会{idx}")

    with CaptureQueriesContext(connection) as ctx:
        guilds = list(Guild.objects.with_member_count().with_leader().filter(is_active=True))
        leaders = [g.get_leader().user.manor.display_name for g in guilds]
        counts = [g.current_member_count for g in guilds]

    assert len(guilds) == 5
    assert len(leaders) == 5
    assert all(c == 1 for c in counts)
    # 固定 2 条 SQL（主查询 + 帮主 prefetch），彻底消除 N+1。
    assert len(ctx) == 2


@pytest.mark.django_db
def test_defense_mission_cannot_retreat(django_user_model):
    from core.exceptions import MissionCannotRetreatError
    from gameplay.services.missions_impl.retreat_command import can_retreat

    user = django_user_model.objects.create_user(username="defense_no_retreat_user", password="pass12345")
    manor = ensure_manor(user)
    defense_mission = MissionTemplate.objects.create(
        key="defense_no_retreat_mission", name="防守禁止撤退", is_defense=True, base_travel_time=600
    )
    run = MissionRun.objects.create(
        manor=manor,
        mission=defense_mission,
        status=MissionRun.Status.ACTIVE,
        started_at=timezone.now() - timedelta(seconds=30),
        travel_time=600,
        return_at=timezone.now() + timedelta(seconds=570),
    )

    assert can_retreat(run) is False
    with pytest.raises(MissionCannotRetreatError, match="防守任务无法撤退"):
        request_retreat(run, mission_run_model=MissionRun, schedule_mission_completion=lambda _r: None)


def test_prod_compose_opt_in_profiles_and_safety_monitor_split_exports():
    import yaml

    from gameplay.services.virtual_player_core import safety_monitor, safety_monitor_evaluation, safety_monitor_snapshot

    compose = yaml.safe_load((PROJECT_ROOT / "docker-compose.prod.split-cache.yml").read_text(encoding="utf-8"))
    services = compose["services"]
    redis_cache_cmd = " ".join(services["redis_cache"]["command"])
    assert "--maxmemory-policy noeviction" in redis_cache_cmd
    assert "allkeys-lru" not in redis_cache_cmd
    assert services["release_init"]["profiles"] == ["release"]
    assert services["release_init"]["environment"]["DJANGO_SYNC_GUEST_TEMPLATES"] == "0"
    assert services["release_init"]["depends_on"]["redis_cache"]["condition"] == "service_healthy"
    assert services["web"]["depends_on"]["redis_cache"]["condition"] == "service_healthy"
    assert services["web"]["environment"]["REDIS_CACHE_URL"] == "${REDIS_SPLIT_CACHE_URL:-redis://redis_cache:6379/2}"

    assert safety_monitor_snapshot is not None
    assert safety_monitor_evaluation is not None
    assert hasattr(safety_monitor, "_arena_scope_from_dimensions")
    for name in safety_monitor.__all__:
        assert hasattr(safety_monitor, name), f"Missing safety_monitor export: {name}"


@pytest.mark.django_db
def test_second_pass_audit_fixes_battle_retreat_guild_admin_images_and_cursor(django_user_model, tmp_path: Path):
    import logging
    import os

    from django.core.exceptions import ValidationError
    from django.core.files.base import ContentFile
    from django.core.files.storage import FileSystemStorage

    from battle.combatants_pkg.guest_builder import _normalize_override_keys
    from battle.models import BattleReport
    from battle.modifier_evaluation import _apply_softcap_once, _multiplier_from_sources
    from battle.simulation.target_selection import _target_weight
    from battle.tasks import _attach_report_to_mission_run
    from core.utils.image_utils import (
        build_deterministic_webp_asset_name,
        is_deterministic_webp_asset_fresh,
        save_deterministic_webp_asset,
    )
    from gameplay.models import ArenaTournament
    from gameplay.tasks._scheduled import scan_finalized_records
    from guilds.models import GuildTroopDonationLog
    from guilds.services.guild_troops import get_today_troop_contribution

    # 1) 战斗 0.0 乘数与软上限在下游消费点均保留 0.0，且覆盖技能保序去重
    assert (
        _multiplier_from_sources(
            {"incoming_damage_multiplier_sources": {"immune": 0.0}},
            flat_key="incoming_damage_multiplier",
            sources_key="incoming_damage_multiplier_sources",
        )
        == 0.0
    )
    assert (
        _multiplier_from_sources(
            {"incoming_damage_multiplier": 0.0},
            flat_key="incoming_damage_multiplier",
            sources_key="incoming_damage_multiplier_sources",
        )
        == 0.0
    )
    assert _apply_softcap_once(500.0, {"threshold": 100, "overflow_ratio": 0.0}) == 100.0
    assert _target_weight(SimpleNamespace(battle_modifiers={"target_weight_multiplier": 0.0})) == 0.0
    assert _normalize_override_keys(SimpleNamespace(pk=1), ["s2", "s1", "s2", "s3", "s1"]) == ["s2", "s1", "s3"]

    # 2) 任务撤退会删除孤儿预生成战报，且异步战报挂载拒绝挂载到撤退中任务
    user = django_user_model.objects.create_user(username="retreat_orphan_clean_user", password="pass12345")
    manor = ensure_manor(user)
    mission = MissionTemplate.objects.create(
        key="retreat_orphan_mission", name="战报清理任务", is_defense=False, base_travel_time=600
    )
    now = timezone.now()
    pre_report = BattleReport.objects.create(
        manor=manor, opponent_name="守军", winner="defender", starts_at=now, completed_at=now
    )
    run = MissionRun.objects.create(
        manor=manor,
        mission=mission,
        status=MissionRun.Status.ACTIVE,
        started_at=now - timedelta(seconds=30),
        travel_time=600,
        return_at=now + timedelta(seconds=1170),
        battle_report=pre_report,
    )
    request_retreat(run, mission_run_model=MissionRun, schedule_mission_completion=lambda _r: None)
    assert not BattleReport.objects.filter(pk=pre_report.pk).exists()
    late_report = BattleReport.objects.create(
        manor=manor, opponent_name="守军", winner="attacker", starts_at=now, completed_at=now
    )
    assert _attach_report_to_mission_run(run.pk, late_report.pk) is None

    # 3) 退帮重置包含 weekly_reset_at，且护院今日捐献跨帮保留不重置
    reset_updates = member_service.build_member_exit_reset_updates(today=timezone.localdate())
    assert reset_updates["weekly_reset_at"] == timezone.localdate()
    gold_tpl, _ = ItemTemplate.objects.get_or_create(
        key="gold_bar", defaults={"name": "金条", "effect_type": "currency"}
    )
    InventoryItem.objects.update_or_create(manor=manor, template=gold_tpl, defaults={"quantity": 200})
    guild_1 = guild_service.create_guild(user, "护院清零帮A")
    member_row = GuildMember.objects.get(user=user)
    troop_tpl, _ = TroopTemplate.objects.get_or_create(key="militia_reset_test", defaults={"name": "民兵"})
    GuildTroopDonationLog.objects.create(
        guild=guild_1,
        member=member_row,
        troop_template=troop_tpl,
        quantity=10,
        donated_at=timezone.now() - timedelta(minutes=5),
    )
    guild_service.disband_guild(guild_1, user)
    from guilds.models import GuildMembershipHistory

    GuildMembershipHistory.objects.filter(user=user).update(left_at=timezone.now() - timedelta(hours=25))
    guild_service.create_guild(user, "护院清零帮B")
    member_row.refresh_from_db()
    assert get_today_troop_contribution(member_row) > 0

    # 4) Admin 写入校验：重复 RECRUITING 赛事触发 ValidationError 而非未捕获 500
    ArenaTournament.objects.create(status=ArenaTournament.Status.RECRUITING)
    dup_tournament = ArenaTournament(status=ArenaTournament.Status.RECRUITING)
    with pytest.raises(ValidationError):
        dup_tournament.clean()

    # 5) 子目录图片命名不冲突且源图更新 / 0 字节文件会触发重新生成
    assert build_deterministic_webp_asset_name("guests/", "monkey/1.png") == "guests/monkey__1.webp"
    assert build_deterministic_webp_asset_name("guests/", "monkey/orange/1.png") == "guests/monkey__orange__1.webp"
    storage = FileSystemStorage(location=str(tmp_path))
    src_file = tmp_path / "src.png"
    src_file.write_bytes(_make_png_bytes())
    (tmp_path / "items").mkdir(parents=True, exist_ok=True)
    empty_target = tmp_path / "items" / "empty.webp"
    empty_target.write_bytes(b"")
    assert is_deterministic_webp_asset_fresh(storage, "items/empty.webp", src_file) is False
    saved = save_deterministic_webp_asset(storage, "items/empty.webp", ContentFile(b"valid-webp-bytes"))
    assert saved == "items/empty.webp" and empty_target.read_bytes() == b"valid-webp-bytes"
    future_ts = empty_target.stat().st_mtime + 60
    os.utime(src_file, (future_ts, future_ts))
    assert is_deterministic_webp_asset_fresh(storage, "items/empty.webp", src_file) is False

    # 6) 游标扫描 limit <= 0 直接返回 0
    assert (
        scan_finalized_records(
            ArenaTournament.objects.none(),
            limit=0,
            finalize=lambda _r: True,
            logger=logging.getLogger(__name__),
            error_message="err %s: %s",
            expected_exceptions=(),
        )
        == 0
    )


@pytest.mark.django_db
def test_gold_bar_freeze_and_consume_follow_canonical_manor_inventory_frozen_lock_order(monkeypatch):
    from trade.services.auction import gold_bars

    events: list[str] = []
    manor = SimpleNamespace(pk=11)
    frozen_record = SimpleNamespace(pk=22)

    class _ManorMgr:
        def select_for_update(self, *args, **kwargs):
            events.append("Manor")
            return SimpleNamespace(get=lambda **kw: manor)

    class _InvMgr:
        def select_for_update(self, *args, **kwargs):
            events.append("InventoryItem")
            item = SimpleNamespace(quantity=100, bound_quantity=0, template=SimpleNamespace(name="金条"))
            return SimpleNamespace(
                filter=lambda **kw: SimpleNamespace(select_related=lambda *a: SimpleNamespace(first=lambda: item))
            )

    class _FrozenMgr:
        def select_for_update(self, *args, **kwargs):
            events.append("FrozenGoldBar")
            return SimpleNamespace(
                select_related=lambda *a: SimpleNamespace(filter=lambda **kw: SimpleNamespace(first=lambda: None)),
                filter=lambda **kw: SimpleNamespace(
                    order_by=lambda *a: SimpleNamespace(values_list=lambda *a, **k: [10])
                ),
            )

        def create(self, **kwargs):
            return SimpleNamespace(**kwargs)

    monkeypatch.setattr(gold_bars.Manor, "objects", _ManorMgr())
    monkeypatch.setattr(gold_bars.InventoryItem, "objects", _InvMgr())
    monkeypatch.setattr(gold_bars.FrozenGoldBar, "objects", _FrozenMgr())

    bid = SimpleNamespace(frozen_gold_bars=0, save=lambda **kw: None)
    gold_bars.freeze_gold_bars(manor, 5, bid)
    assert events == ["Manor", "InventoryItem", "FrozenGoldBar"]

    events.clear()
    gold_bars.consume_frozen_gold_bars(frozen_record, manor)
    assert events == ["Manor", "InventoryItem", "FrozenGoldBar"]


@pytest.mark.django_db
def test_arena_recruiting_create_handles_db_unique_integrity_error_gracefully(monkeypatch):
    from django.db import IntegrityError, transaction

    from core.exceptions import ArenaBusyError
    from gameplay.models import ArenaCoopEvent, ArenaTournament, ArenaWheelEvent
    from gameplay.services.arena import coop_lifecycle, core, wheel_core

    release_calls: list[str] = []

    def _fake_acquire(*args, **kwargs):
        return True, True, "tok"

    def _fake_release(key, *args, **kwargs):
        release_calls.append(key)

    for module in (core, coop_lifecycle, wheel_core):
        monkeypatch.setattr(module, "acquire_best_effort_lock", _fake_acquire)
        monkeypatch.setattr(module, "release_best_effort_lock", _fake_release)

    def _raise_integrity(*args, **kwargs):
        raise IntegrityError("duplicate recruiting_lock_token")

    monkeypatch.setattr(ArenaTournament.objects, "create", _raise_integrity)
    with transaction.atomic():
        with pytest.raises(ArenaBusyError):
            core._get_or_create_recruiting_tournament_locked()

    monkeypatch.setattr(ArenaWheelEvent.objects, "create", _raise_integrity)
    with transaction.atomic():
        with pytest.raises(ArenaBusyError):
            wheel_core._get_or_create_recruiting_event_locked()

    monkeypatch.setattr(ArenaCoopEvent.objects, "create", _raise_integrity)
    base_rules = {
        "enemy": {
            "boss": {"template_key": "boss_key", "display_name": "光明顶首领"},
            "allies": [],
        },
        "rewards": {},
        "daily": {},
    }
    monkeypatch.setattr(coop_lifecycle, "build_event_snapshots", lambda _rules: ({}, {}, {}))
    with transaction.atomic():
        with pytest.raises(ArenaBusyError):
            coop_lifecycle.get_or_create_recruiting_event_locked(
                player_limit=4,
                guest_limit_per_entry=3,
                prepare_duration_seconds=60,
                base_rules=base_rules,
                recruiting_lock_key="arena:coop:test",
                recruiting_lock_timeout=30,
                resolve_boss_initial_hp_fn=lambda _k: 1000,
                virtual_fill_wait_seconds=60,
            )

    assert len(release_calls) == 3


def test_websocket_non_dict_json_rejected_and_online_stats_abnormal_exit_cleans_presence():
    from websocket.consumers.online_stats import OnlineStatsConsumer
    from websocket.consumers.session_guard import SingleSessionWebSocketMixin

    class _DummyConsumer(SingleSessionWebSocketMixin, AsyncJsonWebsocketConsumer):
        def __init__(self):
            self.scope = {"user": SimpleNamespace(id=7), "path": "/ws/test/"}
            self.sent: list[dict] = []
            self.received: list[object] = []
            self._websocket_closing = False

        async def send_json(self, content, close=False):
            self.sent.append(content)

        async def receive_json(self, content, **kwargs):
            self.received.append(content)

    dummy = _DummyConsumer()
    asyncio.run(dummy.receive(text_data="null"))
    asyncio.run(dummy.receive(text_data="[1, 2, 3]"))
    assert dummy.received == []
    assert [item["code"] for item in dummy.sent] == ["invalid_payload", "invalid_payload"]

    consumer = OnlineStatsConsumer()
    consumer.user_id = 42
    consumer.is_real_user = True
    consumer._online_connection_registered = True
    consumer._online_connection_cleaned = False
    consumer.remove_online_connection = AsyncMock()

    async def _run_cleanup():
        await consumer._cleanup_on_consumer_exit()
        await consumer._cleanup_on_consumer_exit()

    asyncio.run(_run_cleanup())
    consumer.remove_online_connection.assert_awaited_once_with(42)
