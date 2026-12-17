"""Wave 3 targeted regression tests for audit P1/P2 fixes."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from battle.models import BattleReport
from battle.modifier_lifecycle import (
    MODIFIER_SCOPE_ACTION,
    MODIFIER_SCOPE_BATTLE,
    register_modifier_source,
    resolve_scoped_source_key,
)
from battle_debugger.config import BattleConfig, BattleDebuggerInputError, ConfigLoader, PartyConfig
from gameplay.models import ItemTemplate
from gameplay.services.manor.core import ensure_manor
from guests.models import Guest, GuestStatus, GuestTemplate
from guests.services.custom_guest import CUSTOM_GUEST_CARD_KEY, ensure_custom_guest_card
from guests.services.equipment_stats import apply_set_bonuses
from guests.services.health import _MedicineStock, _plan_batch_healing
from guests.services.template_identity import _is_non_repeatable
from trade.models import AuctionBid, AuctionRound, AuctionSlot
from trade.services import bank_service
from trade.services.auction.selectors import get_slots_bid_info_batch


def test_black_rarity_hermit_is_non_repeatable():
    assert _is_non_repeatable("black", True) is True
    assert _is_non_repeatable("black", False) is False
    assert _is_non_repeatable("purple", False) is True


def test_batch_healing_plan_caps_occupied_injured_guest_at_twenty_percent():
    guest = SimpleNamespace(pk=101, max_hp=100, current_hp=10, status=GuestStatus.INJURED, level=1)
    med_item = SimpleNamespace(pk=501, quantity=5, template=SimpleNamespace(key="small_pill"))
    plan = _plan_batch_healing(
        [guest],
        [_MedicineStock(med_item, 15)],
        occupied_guest_ids={101},
    )
    assert plan.guest_healing == {101: 15}
    assert plan.item_consumption == {501: 1}


@pytest.mark.django_db
def test_recalculate_guest_set_bonus_clamps_unsigned_stats_to_zero(django_user_model):
    user = django_user_model.objects.create_user(username="wave3_set_clamp_user", password="pass123")
    manor = ensure_manor(user)
    template = GuestTemplate.objects.create(
        key="wave3_set_clamp_tpl",
        name="套装夹紧测试",
        rarity="gray",
        archetype="civil",
        base_attack=10,
        base_intellect=10,
    )
    guest = Guest.objects.create(
        manor=manor,
        template=template,
        force=5,
        intellect=5,
        gear_set_bonus={"force": 50},
    )
    apply_set_bonuses(guest, gear_items=[], persist=True)
    guest.refresh_from_db()
    assert guest.force == 0
    assert guest.gear_set_bonus == {}


def test_modifier_lifecycle_reuses_same_scope_key_after_cross_scope_collision():
    unit = SimpleNamespace(battle_state={})
    register_modifier_source(
        unit,
        scope=MODIFIER_SCOPE_BATTLE,
        container_key="outgoing_damage_multiplier_sources",
        source_key="shared_skill",
    )
    first_action_key = resolve_scoped_source_key(
        unit,
        scope=MODIFIER_SCOPE_ACTION,
        container_key="outgoing_damage_multiplier_sources",
        source_key="shared_skill",
    )
    assert first_action_key == "shared_skill@action"
    register_modifier_source(
        unit,
        scope=MODIFIER_SCOPE_ACTION,
        container_key="outgoing_damage_multiplier_sources",
        source_key=first_action_key,
    )
    # Re-resolving in the same scope must reuse the already-scoped key instead of creating a duplicate.
    second_action_key = resolve_scoped_source_key(
        unit,
        scope=MODIFIER_SCOPE_ACTION,
        container_key="outgoing_damage_multiplier_sources",
        source_key="shared_skill",
    )
    assert second_action_key == "shared_skill@action"


@pytest.mark.parametrize("bad_path", ["__init__", "attacker.__class__", "tunable_params._secret", "attacker..guests"])
def test_battle_debugger_rejects_underscore_or_empty_override_paths(bad_path):
    loader = ConfigLoader()
    base = BattleConfig(name="base", attacker=PartyConfig(), defender=PartyConfig())
    with pytest.raises(BattleDebuggerInputError):
        loader.merge_config(base, {bad_path: 1})


@pytest.mark.django_db
def test_battle_report_view_rejects_unauthorized_viewer_without_loading_rounds(client, django_user_model):
    owner = django_user_model.objects.create_user(username="wave3_report_owner", password="pass123")
    intruder = django_user_model.objects.create_user(username="wave3_report_intruder", password="pass123")
    owner_manor = ensure_manor(owner)
    ensure_manor(intruder)
    now = timezone.now()
    report = BattleReport.objects.create(
        manor=owner_manor,
        opponent_name="测试目标",
        battle_type="mission",
        attacker_team=[],
        attacker_troops={},
        defender_team=[],
        defender_troops={},
        rounds=[{"round": 1, "events": ["secret_payload"]}],
        losses={},
        drops={},
        winner="attacker",
        starts_at=now,
        completed_at=now,
    )
    client.force_login(intruder)
    with CaptureQueriesContext(connection) as queries:
        response = client.get(reverse("battle:report_detail", kwargs={"pk": report.id}))
    assert response.status_code in {403, 404}
    report_table = BattleReport._meta.db_table.lower()
    report_selects = [q["sql"] for q in queries if report_table in q["sql"].lower()]
    assert report_selects
    assert all('"rounds"' not in sql and "`rounds`" not in sql for sql in report_selects)


@pytest.mark.django_db
def test_ensure_custom_guest_card_skips_manor_lock_when_template_missing(django_user_model, monkeypatch):
    user = django_user_model.objects.create_user(username="wave3_missing_card_user", password="pass123")
    manor = ensure_manor(user)
    ItemTemplate.objects.filter(key=CUSTOM_GUEST_CARD_KEY).delete()

    from gameplay.models import Manor

    def _forbid_select_for_update(*_args, **_kwargs):
        raise AssertionError("Manor.select_for_update must not run when custom_guest_card template is missing")

    monkeypatch.setattr(Manor.objects, "select_for_update", _forbid_select_for_update)
    assert ensure_custom_guest_card(manor) is False


@pytest.mark.django_db
def test_build_bank_info_payload_queries_today_exchange_count_once(django_user_model, monkeypatch):
    user = django_user_model.objects.create_user(username="wave3_bank_once_user", password="pass123")
    manor = ensure_manor(user)
    calls = {"today": 0}

    def _count_once(_manor):
        calls["today"] += 1
        return 3

    monkeypatch.setattr(bank_service, "_get_effective_gold_supply_data", lambda: (1000, "db"))
    monkeypatch.setattr(bank_service, "get_today_exchange_count", _count_once)
    payload = bank_service.get_bank_info(manor)
    assert calls["today"] == 1
    assert payload["today_count"] == 3


@pytest.mark.django_db
def test_get_slots_bid_info_batch_does_not_join_manor(django_user_model):
    user = django_user_model.objects.create_user(username="wave3_auction_no_join_user", password="pass123")
    manor = ensure_manor(user)
    template = ItemTemplate.objects.create(key="wave3_auction_item", name="竞拍测试道具", effect_type="tool")
    now = timezone.now()
    auction_round = AuctionRound.objects.create(
        round_number=9981,
        status=AuctionRound.Status.ACTIVE,
        start_at=now,
        end_at=now,
    )
    slot = AuctionSlot.objects.create(
        round=auction_round,
        slot_index=1,
        item_template=template,
        quantity=1,
        starting_price=10,
        current_price=10,
        status=AuctionSlot.Status.ACTIVE,
    )
    AuctionBid.objects.create(
        slot=slot,
        manor=manor,
        amount=12,
        status=AuctionBid.Status.ACTIVE,
    )
    with CaptureQueriesContext(connection) as queries:
        info = get_slots_bid_info_batch([slot], manor=manor)
    assert info[slot.id]["my_bid_amount"] == 12
    assert info[slot.id]["is_safe"] is True
    bid_table = AuctionBid._meta.db_table.lower()
    manor_table = manor._meta.db_table.lower()
    bid_queries = [q["sql"].lower() for q in queries if bid_table in q["sql"].lower()]
    assert bid_queries
    assert all(manor_table not in sql for sql in bid_queries)


def test_caddyfile_sets_security_headers_on_static_media_and_service_worker():
    caddyfile = (Path(__file__).resolve().parents[1] / "docker" / "caddy" / "Caddyfile").read_text(encoding="utf-8")
    assert caddyfile.count('header X-Content-Type-Options "nosniff"') == 5
    assert caddyfile.count('header Referrer-Policy "same-origin"') == 5


@pytest.mark.django_db
def test_cleanup_old_data_cleans_expired_sessions_email_deliveries_and_world_chat_attempts(django_user_model):
    import uuid
    from datetime import timedelta

    from django.contrib.sessions.models import Session

    from accounts.models import EmailVerificationDelivery
    from gameplay.models import WorldChatSendAttempt
    from gameplay.tasks.maintenance import (
        EMAIL_DELIVERY_RETENTION_DAYS,
        WORLD_CHAT_ATTEMPT_RETENTION_DAYS,
        cleanup_old_data_task,
    )

    user = django_user_model.objects.create_user(username="wave3_disk_cleanup_user", password="pass123")
    manor = ensure_manor(user)
    now = timezone.now()
    today = timezone.localdate(now)

    Session.objects.create(session_key="expired_wave3_sess", session_data="abc", expire_date=now - timedelta(hours=1))
    Session.objects.create(session_key="active_wave3_sess", session_data="abc", expire_date=now + timedelta(hours=1))

    old_email = EmailVerificationDelivery.objects.create(
        user=user,
        provider="resend",
        verification_url="https://example.test/verify/old",
        quota_month=today.replace(day=1),
        quota_day=today,
        status=EmailVerificationDelivery.Status.SENT,
    )
    pending_email = EmailVerificationDelivery.objects.create(
        user=user,
        provider="resend",
        verification_url="https://example.test/verify/pending",
        quota_month=today.replace(day=1),
        quota_day=today,
        status=EmailVerificationDelivery.Status.PENDING,
    )
    EmailVerificationDelivery.objects.filter(pk__in=[old_email.pk, pending_email.pk]).update(
        created_at=now - timedelta(days=EMAIL_DELIVERY_RETENTION_DAYS + 1)
    )

    old_chat = WorldChatSendAttempt.objects.create(
        user=user,
        manor=manor,
        operation_id=uuid.uuid4(),
        text="old published",
        status=WorldChatSendAttempt.Status.PUBLISHED,
    )
    pending_chat = WorldChatSendAttempt.objects.create(
        user=user,
        manor=manor,
        operation_id=uuid.uuid4(),
        text="old pending",
        status=WorldChatSendAttempt.Status.PENDING,
    )
    WorldChatSendAttempt.objects.filter(pk__in=[old_chat.pk, pending_chat.pk]).update(
        created_at=now - timedelta(days=WORLD_CHAT_ATTEMPT_RETENTION_DAYS + 1)
    )

    cleanup_old_data_task.run()

    assert not Session.objects.filter(session_key="expired_wave3_sess").exists()
    assert Session.objects.filter(session_key="active_wave3_sess").exists()
    assert not EmailVerificationDelivery.objects.filter(pk=old_email.pk).exists()
    assert EmailVerificationDelivery.objects.filter(pk=pending_email.pk).exists()
    assert not WorldChatSendAttempt.objects.filter(pk=old_chat.pk).exists()
    assert WorldChatSendAttempt.objects.filter(pk=pending_chat.pk).exists()


@pytest.mark.django_db
def test_arena_ladder_revenge_records_not_crowded_out_by_recent_attacks(django_user_model):
    from datetime import timedelta

    from gameplay.models import ArenaLadderMatch, ArenaLadderParticipant
    from gameplay.selectors.arena.ladder import build_ladder_page_context
    from gameplay.services.arena.ladder_core import get_or_create_active_ladder_season

    u_self = django_user_model.objects.create_user(username="wave3_revenge_self", password="pass123")
    u_foe = django_user_model.objects.create_user(username="wave3_revenge_foe", password="pass123")
    m_self = ensure_manor(u_self)
    m_foe = ensure_manor(u_foe)
    m_self.prestige = 1000
    m_self.save(update_fields=["prestige"])
    m_foe.prestige = 1000
    m_foe.save(update_fields=["prestige"])

    now = timezone.now()
    season = get_or_create_active_ladder_season(now=now)
    ArenaLadderParticipant.objects.create(season=season, manor=m_self, score=500, peak_score=500)
    ArenaLadderParticipant.objects.create(season=season, manor=m_foe, score=500, peak_score=500)

    def_loss = ArenaLadderMatch.objects.create(
        season=season,
        attacker_manor=m_foe,
        defender_manor=m_self,
        attacker_won=True,
        attacker_score_before=500,
        attacker_score_after=520,
        attacker_score_delta=20,
        defender_score_before=500,
        defender_score_after=480,
        defender_score_delta=-20,
    )
    ArenaLadderMatch.objects.filter(pk=def_loss.pk).update(created_at=now - timedelta(hours=2))

    # 26 newer attacks push def_loss out of recent_matches[:25], yet revenge_records must keep it.
    for idx in range(26):
        match = ArenaLadderMatch.objects.create(
            season=season,
            attacker_manor=m_self,
            defender_manor=m_foe,
            attacker_won=True,
            attacker_score_before=500,
            attacker_score_after=510,
            attacker_score_delta=10,
            defender_score_before=500,
            defender_score_after=490,
            defender_score_delta=-10,
        )
        ArenaLadderMatch.objects.filter(pk=match.pk).update(created_at=now - timedelta(minutes=26 - idx))

    ctx = build_ladder_page_context(m_self, now=now)
    assert len(ctx["recent_matches"]) == 25
    assert all(row["id"] != def_loss.pk for row in ctx["recent_matches"])
    assert any(row["id"] == def_loss.pk and row["can_revenge"] is True for row in ctx["revenge_records"])


@pytest.mark.django_db
def test_exchange_whitelist_enforces_max_entries_cap(django_user_model, monkeypatch):
    from core.exceptions import GuildWarehouseError
    from guilds.models import Guild, GuildMember
    from guilds.services import exchange_whitelist as wl

    leader = django_user_model.objects.create_user(username="wave3_wl_cap_leader", password="pass123")
    ensure_manor(leader)
    guild = Guild.objects.create(name="白名单上限帮", founder=leader, is_active=True)
    GuildMember.objects.create(guild=guild, user=leader, position="leader", is_active=True)

    from gameplay.models import ItemTemplate
    from guilds.models import GuildWarehouse

    ItemTemplate.objects.get_or_create(
        key="wl_cap_item_a",
        defaults={"name": "白名单测试甲", "effect_type": ItemTemplate.EffectType.TOOL, "is_usable": True},
    )
    ItemTemplate.objects.get_or_create(
        key="wl_cap_item_b",
        defaults={"name": "白名单测试乙", "effect_type": ItemTemplate.EffectType.TOOL, "is_usable": True},
    )
    ItemTemplate.objects.get_or_create(
        key="wl_cap_item_c",
        defaults={"name": "白名单测试丙", "effect_type": ItemTemplate.EffectType.TOOL, "is_usable": True},
    )
    GuildWarehouse.objects.create(guild=guild, item_key="wl_cap_item_a", quantity=1, contribution_cost=100)
    GuildWarehouse.objects.create(guild=guild, item_key="wl_cap_item_b", quantity=1, contribution_cost=100)
    GuildWarehouse.objects.create(guild=guild, item_key="wl_cap_item_c", quantity=1, contribution_cost=100)

    monkeypatch.setattr(wl, "MAX_EXCHANGE_WHITELIST_ITEMS", 2)
    wl.add_exchange_whitelist_item(guild, leader, "wl_cap_item_a")
    wl.add_exchange_whitelist_item(guild, leader, "wl_cap_item_b")
    # Re-adding existing key remains idempotent at cap.
    res = wl.add_exchange_whitelist_item(guild, leader, "wl_cap_item_a")
    assert res["created"] is False
    # Adding a third distinct item fails cleanly.
    with pytest.raises(GuildWarehouseError, match="最多配置"):
        wl.add_exchange_whitelist_item(guild, leader, "wl_cap_item_c")


def test_warehouse_fallback_image_probe_is_cached(monkeypatch):
    from guilds.services import warehouse as guild_warehouse
    from guilds.services import warehouse_display

    guild_warehouse._resolve_fallback_item_image_url.cache_clear()
    calls = {"exists": 0}

    def _fake_exists(path: str) -> bool:
        calls["exists"] += 1
        return path.endswith(".webp")

    monkeypatch.setattr(warehouse_display.default_storage, "exists", _fake_exists)
    monkeypatch.setattr(warehouse_display.default_storage, "url", lambda path: f"/media/{path}")

    url1 = guild_warehouse.get_item_display_image_url("custom_x", None, {"image": "custom_x.png"})
    url2 = guild_warehouse.get_item_display_image_url("custom_x", None, {"image": "custom_x.png"})
    assert url1 == "/media/items/custom_x.webp"
    assert url2 == url1
    assert calls["exists"] == 1
    guild_warehouse._resolve_fallback_item_image_url.cache_clear()


def test_layer_boundaries_clean_without_reverse_or_http_imports():
    root = Path(__file__).resolve().parents[1]
    assert "gameplay.views" not in (root / "gameplay/selectors/production.py").read_text(encoding="utf-8")
    assert "django.http" not in (root / "gameplay/selectors/arena/rings.py").read_text(encoding="utf-8")
    assert "from gameplay" not in (root / "core/middleware/single_session.py").read_text(encoding="utf-8")
    assert "from gameplay" not in (root / "core/utils/rate_limit.py").read_text(encoding="utf-8")


@pytest.mark.django_db
def test_django_admin_hot_tables_enforce_raw_id_select_related_and_defer(django_user_model):
    from datetime import timedelta

    from django.contrib import admin
    from django.test import RequestFactory

    from accounts.models import EmailVerificationDelivery
    from gameplay.admin.messages import SendMessageForm
    from gameplay.models import BotProfile, MissionRun, RaidRun
    from guests.models import RecruitmentRecord, TrainingLog
    from guilds.models import GuildHeroPoolEntry
    from trade.models import ShopPurchaseLog

    checked_models = (
        BattleReport,
        MissionRun,
        RaidRun,
        GuildHeroPoolEntry,
        TrainingLog,
        RecruitmentRecord,
        ShopPurchaseLog,
        EmailVerificationDelivery,
    )
    for model in checked_models:
        model_admin = admin.site._registry[model]
        assert model_admin.raw_id_fields, f"{model.__name__} admin missing raw_id_fields"
        assert model_admin.list_select_related, f"{model.__name__} admin missing list_select_related"
        assert (
            model_admin.show_full_result_count is False
        ), f"{model.__name__} admin missing show_full_result_count=False"

    human_user = django_user_model.objects.create_user(username="wave3_admin_human", password="pass123")
    bot_user = django_user_model.objects.create_user(username="wave3_admin_bot", password="pass123")
    human_manor = ensure_manor(human_user)
    bot_manor = ensure_manor(bot_user)
    now = timezone.now()
    BotProfile.objects.create(
        manor=bot_manor,
        archetype=BotProfile.Archetype.DOJO,
        state=BotProfile.State.ACTIVE,
        prestige_band="middle",
        target_prestige_band="middle",
        current_prestige_band="middle",
        growth_seed=202,
        growth_stage=3,
        next_growth_at=now + timedelta(hours=1),
        abandon_at=now + timedelta(days=30),
        retire_at=now + timedelta(days=60),
    )

    recipient_ids = set(SendMessageForm().fields["recipients"].queryset.values_list("pk", flat=True))
    assert human_user.pk in recipient_ids
    assert bot_user.pk not in recipient_ids

    BattleReport.objects.create(
        manor=human_manor,
        opponent_name="管理员列表测试",
        battle_type="mission",
        attacker_team=[{"guest_id": 1}],
        attacker_troops={},
        defender_team=[{"guest_id": 2}],
        defender_troops={},
        rounds=[{"round": 1, "events": ["heavy_payload"]}],
        losses={},
        drops={},
        winner="attacker",
        starts_at=now,
        completed_at=now,
    )
    request = RequestFactory().get("/admin/battle/battlereport/")
    request.user = human_user
    report_admin = admin.site._registry[BattleReport]
    with CaptureQueriesContext(connection) as queries:
        rows = list(report_admin.get_queryset(request))
    assert rows
    report_sql = " ".join(q["sql"] for q in queries)
    for deferred_col in ("rounds", "attacker_team", "defender_team"):
        assert f'"{deferred_col}"' not in report_sql
        assert f"`{deferred_col}`" not in report_sql


@pytest.mark.django_db
def test_rename_virtual_players_dry_run_and_apply_preserve_real_manors(django_user_model):
    from datetime import timedelta
    from io import StringIO

    from django.core.management import call_command

    from gameplay.models import BotProfile

    human_user = django_user_model.objects.create_user(username="wave3_rename_human", password="pass123")
    bot_user = django_user_model.objects.create_user(username="wave3_rename_bot", password="pass123")
    human_manor = ensure_manor(human_user)
    bot_manor = ensure_manor(bot_user)
    human_manor.name = "真人旧庄园"
    human_manor.save(update_fields=["name"])
    bot_manor.name = "测试虚拟庄园"
    bot_manor.save(update_fields=["name"])
    now = timezone.now()
    BotProfile.objects.create(
        manor=bot_manor,
        archetype=BotProfile.Archetype.DOJO,
        state=BotProfile.State.ACTIVE,
        prestige_band="middle",
        target_prestige_band="middle",
        current_prestige_band="middle",
        growth_seed=303,
        growth_stage=3,
        next_growth_at=now + timedelta(hours=1),
        abandon_at=now + timedelta(days=30),
        retire_at=now + timedelta(days=60),
    )

    dry_out = StringIO()
    call_command("rename_virtual_players", "--scope", "all", "--seed", "12345", stdout=dry_out)
    human_manor.refresh_from_db()
    bot_manor.refresh_from_db()
    assert human_manor.name == "真人旧庄园"
    assert bot_manor.name == "测试虚拟庄园"
    assert "[DRY-RUN]" in dry_out.getvalue()

    apply_out = StringIO()
    call_command("rename_virtual_players", "--scope", "all", "--seed", "12345", "--apply", stdout=apply_out)
    human_manor.refresh_from_db()
    bot_manor.refresh_from_db()
    assert human_manor.name == "真人旧庄园"
    assert bot_manor.name != "测试虚拟庄园"
    assert bot_manor.name.strip()
    assert "[APPLY]" in apply_out.getvalue()

    with pytest.raises(SystemExit) as exc_info:
        call_command("rename_virtual_players", "--limit", "-1")
    assert exc_info.value.code == 2


@pytest.mark.django_db(transaction=True)
def test_reconcile_wending_tier_boundary_opens_transaction_for_select_for_update(django_user_model, monkeypatch):
    from django.db import transaction

    from gameplay.models import ArenaLadderParticipant
    from gameplay.services.arena.ladder_core import get_or_create_active_ladder_season, reconcile_wending_tier_boundary

    user = django_user_model.objects.create_user(username="wave3_wending_tx", password="pass123")
    manor = ensure_manor(user)
    season = get_or_create_active_ladder_season()
    participant = ArenaLadderParticipant.objects.create(
        season=season,
        manor=manor,
        score=2600,
        peak_score=2600,
        tier_key="zongshi",
        peak_tier_key="zongshi",
    )

    observed_in_atomic: list[bool] = []
    orig_select_for_update = ArenaLadderParticipant.objects.select_for_update

    def _recording_select_for_update(*args, **kwargs):
        observed_in_atomic.append(bool(transaction.get_connection().in_atomic_block))
        return orig_select_for_update(*args, **kwargs)

    monkeypatch.setattr(ArenaLadderParticipant.objects, "select_for_update", _recording_select_for_update)

    assert not transaction.get_connection().in_atomic_block
    updated = reconcile_wending_tier_boundary(season)
    assert updated == 1
    assert observed_in_atomic == [True]
    participant.refresh_from_db()
    assert participant.tier_key == "wending"


def test_reset_participant_daily_counters_does_not_regress_future_daily_date():
    from datetime import date

    from gameplay.services.arena.ladder_core import _reset_participant_daily_counters_if_needed

    participant = SimpleNamespace(
        daily_date=date(2026, 12, 7),
        daily_challenges_used=3,
        daily_wins=2,
        daily_extra_buys=1,
        daily_refreshes_used=1,
        daily_defense_count=2,
        daily_defense_score_loss=10,
        daily_defense_score_gain=5,
        daily_defense_coins=0,
    )
    dirty = _reset_participant_daily_counters_if_needed(participant, today=date(2026, 12, 6))
    assert dirty == []
    assert participant.daily_date == date(2026, 12, 7)
    assert participant.daily_challenges_used == 3
    assert participant.daily_defense_count == 2


def test_filter_releasable_battle_lease_guest_ids_decodes_bytes_tokens(monkeypatch):
    from battle.deployment import build_battle_guest_deploy_lease_key, filter_releasable_battle_lease_guest_ids

    key = build_battle_guest_deploy_lease_key(42)
    monkeypatch.setattr("battle.deployment.cache.get_many", lambda _keys: {key: b"lease-token-1"})
    assert filter_releasable_battle_lease_guest_ids({42: "lease-token-1"}) == [42]


@pytest.mark.django_db
def test_advance_due_expeditions_logs_warning_when_rally_errors_nonzero(monkeypatch, caplog):
    import logging

    from gameplay.services.season import expeditions as exp_mod
    from gameplay.services.season import rallies as rallies_mod

    monkeypatch.setattr(rallies_mod, "advance_due_rallies", lambda _now, _limit: {"rallies": 1, "rally_errors": 2})

    with caplog.at_level(logging.WARNING, logger="gameplay.services.season.expeditions"):
        exp_mod.advance_due_expeditions(now=timezone.now(), limit=5)

    assert any("rallies=1 errors=2" in rec.getMessage() for rec in caplog.records)
