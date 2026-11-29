"""Tests for reconciling outbound marching raids when Lu Bu is released or capacity shrinks."""

from __future__ import annotations

import random
from datetime import timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest
from django.utils import timezone

from battle.models import TroopTemplate
from gameplay.models import Message, PlayerTroop, RaidRun, TroopBankStorage
from gameplay.services.battle_snapshots import build_guest_battle_snapshots
from gameplay.services.manor.troop_capacity import MANOR_TROOP_CAPACITY
from gameplay.services.raid.combat import battle as combat_battle
from gameplay.services.raid.combat import capture as capture_service
from gameplay.services.raid.combat import messaging as raid_messaging
from gameplay.services.raid.combat import runs as combat_runs
from gameplay.services.raid.combat.troops import _extract_raid_troops_lost, trim_troop_loadout_to_capacity
from guests.models import Guest, GuestStatus, GuestTemplate, WorldUniqueGuest
from guests.services.world_unique import (
    WORLD_UNIQUE_LUBU_SCROLL_ITEM_KEY,
    WORLD_UNIQUE_LUBU_TEMPLATE_KEY,
    claim_world_unique_guest_from_scroll,
)


def _key(prefix: str) -> str:
    return f"{prefix}_{uuid4().hex[:10]}"


def _lubu_template() -> GuestTemplate:
    template, _created = GuestTemplate.objects.get_or_create(
        key=WORLD_UNIQUE_LUBU_TEMPLATE_KEY,
        defaults={
            "name": "吕布",
            "archetype": "military",
            "rarity": "orange",
            "base_attack": 150,
            "base_intellect": 80,
            "base_defense": 110,
            "base_agility": 100,
            "base_luck": 50,
            "base_hp": 1400,
        },
    )
    if not template.is_world_unique or template.recruitable:
        template.is_world_unique = True
        template.recruitable = False
        template.save(update_fields=["is_world_unique", "recruitable"])
    state, _created = WorldUniqueGuest.objects.get_or_create(template=template)
    state.status = WorldUniqueGuest.Status.WILD
    state.owner_manor = None
    state.owner_guest = None
    state.save(update_fields=["status", "owner_manor", "owner_guest", "updated_at"])
    return template


def _claim_lubu(manor) -> Guest:
    return claim_world_unique_guest_from_scroll(
        manor,
        WORLD_UNIQUE_LUBU_SCROLL_ITEM_KEY,
        _lubu_template(),
        rng=random.Random(1),
    )


def _ensure_troop_template(key: str = "arrow_god", name: str = "箭神") -> TroopTemplate:
    template, _created = TroopTemplate.objects.get_or_create(
        key=key,
        defaults={
            "name": name,
            "base_attack": 80,
            "base_defense": 60,
            "base_hp": 200,
            "priority": 10,
        },
    )
    return template


def _total_stored_troops(manor, troop_key: str) -> int:
    manor_count = (
        PlayerTroop.objects.filter(manor=manor, troop_template__key=troop_key).values_list("count", flat=True).first()
        or 0
    )
    bank_count = (
        TroopBankStorage.objects.filter(manor=manor, troop_template__key=troop_key)
        .values_list("count", flat=True)
        .first()
        or 0
    )
    return int(manor_count) + int(bank_count)


def _create_companion(manor, *, level: int = 20) -> Guest:
    template = GuestTemplate.objects.create(
        key=_key("companion_tpl"),
        name="随行门客",
        archetype="military",
        rarity="purple",
        base_attack=120,
        base_intellect=90,
        base_defense=100,
        base_agility=90,
        base_luck=50,
        base_hp=1500,
    )
    return Guest.objects.create(
        manor=manor,
        template=template,
        status=GuestStatus.DEPLOYED,
        level=level,
        force=180,
        intellect=120,
        defense_stat=130,
        agility=100,
        current_hp=template.base_hp,
    )


def test_trim_troop_loadout_to_capacity_handles_single_multi_tier_and_same_tier_deterministically():
    # Within capacity -> unchanged
    assert trim_troop_loadout_to_capacity({"arrow_god": 500}, 500) == ({"arrow_god": 500}, {})

    # Zero capacity -> refund all
    assert trim_troop_loadout_to_capacity({"arrow_god": 333}, 0) == ({}, {"arrow_god": 333})

    # Production Raid#5640 exact numbers
    kept, excess = trim_troop_loadout_to_capacity({"arrow_god": 3001}, 2668)
    assert kept == {"arrow_god": 2668}
    assert excess == {"arrow_god": 333}

    # Multi-tier: keep higher-tier troops first (arrow_god T4 > dao_ke T1)
    kept_multi, excess_multi = trim_troop_loadout_to_capacity({"dao_ke": 500, "arrow_god": 2500}, 2668)
    assert kept_multi == {"arrow_god": 2500, "dao_ke": 168}
    assert excess_multi == {"dao_ke": 332}

    # Same-tier deterministic proportional split
    kept_same, excess_same = trim_troop_loadout_to_capacity({"arrow_god": 1500, "dao_sheng": 1500}, 2668)
    assert kept_same == {"arrow_god": 1334, "dao_sheng": 1334}
    assert excess_same == {"arrow_god": 166, "dao_sheng": 166}

    # Odd remainder tie-break is deterministic and conserves every unit
    orig = {"arrow_god": 100, "dao_sheng": 100, "jian_sheng": 100}
    kept_odd, excess_odd = trim_troop_loadout_to_capacity(orig, 200)
    assert sum(kept_odd.values()) == 200
    assert sum(excess_odd.values()) == 100
    assert all(v > 0 for v in kept_odd.values())
    assert all(v > 0 for v in excess_odd.values())
    for key, count in orig.items():
        assert kept_odd.get(key, 0) + excess_odd.get(key, 0) == count
    assert trim_troop_loadout_to_capacity(orig, 200) == (kept_odd, excess_odd)


@pytest.mark.django_db
def test_lubu_defensive_loss_trims_and_refunds_outbound_raid_troops_and_battle_completes(manor_factory):
    owner, _ = manor_factory(username=_key("lubu_trim_owner"))
    raider, _ = manor_factory(username=_key("lubu_trim_raider"))
    target, _ = manor_factory(username=_key("lubu_trim_target"))
    _ensure_troop_template("arrow_god", "箭神")

    lubu = _claim_lubu(owner)
    lubu.status = GuestStatus.DEPLOYED
    lubu.save(update_fields=["status"])
    companion = _create_companion(owner, level=25)

    lubu_cap = lubu.troop_capacity
    companion_cap = companion.troop_capacity
    dispatched_total = lubu_cap + companion_cap
    assert lubu_cap > 0 and companion_cap > 0

    now = timezone.now()
    outbound_run = RaidRun.objects.create(
        attacker=owner,
        defender=target,
        status=RaidRun.Status.MARCHING,
        guest_snapshots=build_guest_battle_snapshots([lubu, companion], include_identity=True),
        troop_loadout={"arrow_god": dispatched_total},
        travel_time=60,
        battle_at=now - timedelta(seconds=1),
        return_at=now + timedelta(seconds=59),
    )
    outbound_run.guests.add(lubu, companion)

    # Simulate owner losing a defensive battle while Lu Bu is marching out.
    losing_run = SimpleNamespace(attacker=raider, defender=owner)
    result = capture_service._release_losing_world_unique_guest(
        losing_run,
        SimpleNamespace(winner="attacker", attacker_team=[], defender_team=[]),
        True,
    )

    outbound_run.refresh_from_db()
    assert result is not None
    assert result["returned_troop_count"] == lubu_cap
    assert "recalled_raid_count" not in result
    assert outbound_run.status == RaidRun.Status.MARCHING
    assert [snap["guest_id"] for snap in outbound_run.guest_snapshots] == [companion.pk]
    assert outbound_run.troop_loadout == {"arrow_god": companion_cap}
    assert _total_stored_troops(owner, "arrow_god") == lubu_cap

    # Outbound raid arrives and executes battle cleanly with zero BattlePreparationError.
    combat_battle.process_raid_battle(outbound_run, now=now)
    outbound_run.refresh_from_db()
    assert outbound_run.status == RaidRun.Status.RETURNING
    assert outbound_run.battle_report is not None

    # Finalize return and verify strict troop conservation (no loss, no double-refund).
    finalized = combat_runs.finalize_raid(outbound_run, now=outbound_run.return_at + timedelta(seconds=1))
    assert finalized is True
    outbound_run.refresh_from_db()
    companion.refresh_from_db()
    assert outbound_run.status == RaidRun.Status.COMPLETED
    assert companion.status in {GuestStatus.IDLE, GuestStatus.INJURED}

    casualties = _extract_raid_troops_lost({"arrow_god": companion_cap}, outbound_run.battle_report).get("arrow_god", 0)
    assert _total_stored_troops(owner, "arrow_god") + casualties == dispatched_total


@pytest.mark.django_db
def test_retreat_after_lubu_trim_does_not_double_refund_troops(manor_factory):
    owner, _ = manor_factory(username=_key("lubu_retreat_owner"))
    raider, _ = manor_factory(username=_key("lubu_retreat_raider"))
    target, _ = manor_factory(username=_key("lubu_retreat_target"))
    _ensure_troop_template("arrow_god", "箭神")

    lubu = _claim_lubu(owner)
    lubu.status = GuestStatus.DEPLOYED
    lubu.save(update_fields=["status"])
    companion = _create_companion(owner, level=20)
    dispatched_total = lubu.troop_capacity + companion.troop_capacity

    now = timezone.now()
    outbound_run = RaidRun.objects.create(
        attacker=owner,
        defender=target,
        status=RaidRun.Status.MARCHING,
        guest_snapshots=build_guest_battle_snapshots([lubu, companion], include_identity=True),
        troop_loadout={"arrow_god": dispatched_total},
        travel_time=600,
        battle_at=now + timedelta(seconds=500),
        return_at=now + timedelta(seconds=1100),
    )
    outbound_run.guests.add(lubu, companion)

    capture_service._release_losing_world_unique_guest(
        SimpleNamespace(attacker=raider, defender=owner),
        SimpleNamespace(winner="attacker", attacker_team=[], defender_team=[]),
        True,
    )
    outbound_run.refresh_from_db()
    assert _total_stored_troops(owner, "arrow_god") == lubu.troop_capacity

    combat_runs.request_raid_retreat(outbound_run)
    outbound_run.refresh_from_db()
    assert outbound_run.status == RaidRun.Status.RETREATED

    assert combat_runs.finalize_raid(outbound_run, now=outbound_run.return_at + timedelta(seconds=1)) is True
    outbound_run.refresh_from_db()
    companion.refresh_from_db()
    assert outbound_run.status == RaidRun.Status.COMPLETED
    assert companion.status == GuestStatus.IDLE
    assert _total_stored_troops(owner, "arrow_god") == dispatched_total


@pytest.mark.django_db
def test_solo_lubu_marching_raid_recalls_cleanly_and_refunds_once(manor_factory):
    owner, _ = manor_factory(username=_key("lubu_solo_owner"))
    raider, _ = manor_factory(username=_key("lubu_solo_raider"))
    target, _ = manor_factory(username=_key("lubu_solo_target"))
    _ensure_troop_template("arrow_god", "箭神")

    lubu = _claim_lubu(owner)
    lubu.status = GuestStatus.DEPLOYED
    lubu.save(update_fields=["status"])
    dispatched = lubu.troop_capacity

    now = timezone.now()
    outbound_run = RaidRun.objects.create(
        attacker=owner,
        defender=target,
        status=RaidRun.Status.MARCHING,
        guest_snapshots=build_guest_battle_snapshots([lubu], include_identity=True),
        troop_loadout={"arrow_god": dispatched},
        travel_time=600,
        battle_at=now + timedelta(seconds=500),
        return_at=now + timedelta(seconds=1100),
    )
    outbound_run.guests.add(lubu)

    result = capture_service._release_losing_world_unique_guest(
        SimpleNamespace(attacker=raider, defender=owner),
        SimpleNamespace(winner="attacker", attacker_team=[], defender_team=[]),
        True,
    )

    outbound_run.refresh_from_db()
    assert result is not None
    assert result["recalled_raid_count"] == 1
    assert result["returned_troop_count"] == dispatched
    assert outbound_run.status == RaidRun.Status.COMPLETED
    assert outbound_run.is_retreating is True
    assert outbound_run.guest_snapshots == []
    assert outbound_run.troop_loadout == {}
    assert outbound_run.completed_at is not None
    assert _total_stored_troops(owner, "arrow_god") == dispatched

    # Subsequent battle/finalize triggers must be safe no-ops without double-refunding.
    combat_battle.process_raid_battle(outbound_run, now=now + timedelta(hours=1))
    combat_runs.finalize_raid(outbound_run, now=now + timedelta(hours=1))
    assert _total_stored_troops(owner, "arrow_god") == dispatched


@pytest.mark.django_db
def test_lubu_trim_overflows_cleanly_to_troop_bank_when_manor_is_full(manor_factory):
    owner, _ = manor_factory(username=_key("lubu_bank_owner"))
    raider, _ = manor_factory(username=_key("lubu_bank_raider"))
    target, _ = manor_factory(username=_key("lubu_bank_target"))
    arrow_tpl = _ensure_troop_template("arrow_god", "箭神")

    PlayerTroop.objects.create(manor=owner, troop_template=arrow_tpl, count=MANOR_TROOP_CAPACITY)

    lubu = _claim_lubu(owner)
    lubu.status = GuestStatus.DEPLOYED
    lubu.save(update_fields=["status"])
    companion = _create_companion(owner, level=20)
    dispatched_total = lubu.troop_capacity + companion.troop_capacity

    now = timezone.now()
    outbound_run = RaidRun.objects.create(
        attacker=owner,
        defender=target,
        status=RaidRun.Status.MARCHING,
        guest_snapshots=build_guest_battle_snapshots([lubu, companion], include_identity=True),
        troop_loadout={"arrow_god": dispatched_total},
        travel_time=600,
        battle_at=now + timedelta(seconds=500),
        return_at=now + timedelta(seconds=1100),
    )
    outbound_run.guests.add(lubu, companion)

    capture_service._release_losing_world_unique_guest(
        SimpleNamespace(attacker=raider, defender=owner),
        SimpleNamespace(winner="attacker", attacker_team=[], defender_team=[]),
        True,
    )

    outbound_run.refresh_from_db()
    assert outbound_run.troop_loadout == {"arrow_god": companion.troop_capacity}
    bank_count = (
        TroopBankStorage.objects.filter(manor=owner, troop_template=arrow_tpl).values_list("count", flat=True).first()
        or 0
    )
    assert bank_count == lubu.troop_capacity


@pytest.mark.django_db
def test_lubu_defensive_loss_leaves_troops_untouched_when_within_remaining_capacity(manor_factory):
    owner, _ = manor_factory(username=_key("lubu_within_owner"))
    raider, _ = manor_factory(username=_key("lubu_within_raider"))
    target, _ = manor_factory(username=_key("lubu_within_target"))
    _ensure_troop_template("arrow_god", "箭神")

    lubu = _claim_lubu(owner)
    lubu.status = GuestStatus.DEPLOYED
    lubu.save(update_fields=["status"])
    companion = _create_companion(owner, level=20)
    safe_loadout = max(1, companion.troop_capacity - 10)

    outbound_run = RaidRun.objects.create(
        attacker=owner,
        defender=target,
        status=RaidRun.Status.MARCHING,
        guest_snapshots=build_guest_battle_snapshots([lubu, companion], include_identity=True),
        troop_loadout={"arrow_god": safe_loadout},
    )
    outbound_run.guests.add(lubu, companion)

    result = capture_service._release_losing_world_unique_guest(
        SimpleNamespace(attacker=raider, defender=owner),
        SimpleNamespace(winner="attacker", attacker_team=[], defender_team=[]),
        True,
    )

    outbound_run.refresh_from_db()
    assert result is not None
    assert "returned_troop_count" not in result
    assert "recalled_raid_count" not in result
    assert outbound_run.troop_loadout == {"arrow_god": safe_loadout}
    assert _total_stored_troops(owner, "arrow_god") == 0


@pytest.mark.django_db
def test_process_raid_battle_defense_in_depth_trims_legacy_over_capacity_marching_run(manor_factory):
    attacker, _ = manor_factory(username=_key("raid_guard_attacker"))
    defender, _ = manor_factory(username=_key("raid_guard_defender"))
    _ensure_troop_template("arrow_god", "箭神")

    companion = _create_companion(attacker, level=20)
    companion_cap = companion.troop_capacity
    overflow = 120
    original_total = companion_cap + overflow

    now = timezone.now()
    # Pre-existing legacy state: snapshot already lost a guest, troop_loadout still exceeds capacity.
    run = RaidRun.objects.create(
        attacker=attacker,
        defender=defender,
        status=RaidRun.Status.MARCHING,
        guest_snapshots=build_guest_battle_snapshots([companion], include_identity=True),
        troop_loadout={"arrow_god": original_total},
        travel_time=60,
        battle_at=now - timedelta(seconds=1),
        return_at=now + timedelta(seconds=59),
    )
    run.guests.add(companion)

    combat_battle.process_raid_battle(run, now=now)
    run.refresh_from_db()
    assert run.status == RaidRun.Status.RETURNING
    assert run.battle_report is not None
    assert run.troop_loadout == {"arrow_god": companion_cap}
    assert _total_stored_troops(attacker, "arrow_god") == overflow

    assert combat_runs.finalize_raid(run, now=run.return_at + timedelta(seconds=1)) is True
    casualties = _extract_raid_troops_lost({"arrow_god": companion_cap}, run.battle_report).get("arrow_god", 0)
    assert _total_stored_troops(attacker, "arrow_god") + casualties == original_total


def test_unique_guest_march_impact_notice_is_private_to_loser(monkeypatch):
    sent: list[dict[str, object]] = []
    monkeypatch.setattr(raid_messaging, "create_message", lambda **kwargs: sent.append(kwargs))

    attacker = SimpleNamespace(location_display="江南", display_name="进攻方")
    defender = SimpleNamespace(display_name="防守方")
    report = object()

    # Case 1: excess troops returned while remaining squad keeps marching
    run_trimmed = SimpleNamespace(
        is_attacker_victory=True,
        battle_rewards={
            "unique_guest_loss": {
                "guest_name": "吕布",
                "returned_gear_count": 11,
                "returned_troop_count": 333,
            }
        },
        loot_resources={},
        loot_items={},
        attacker_prestige_change=10,
        defender_prestige_change=-20,
        attacker=attacker,
        defender=defender,
        battle_report=report,
    )
    raid_messaging._send_raid_battle_messages(run_trimmed)

    assert len(sent) == 3
    attacker_msg, _defender_msg, loser_notice = sent
    assert "333" not in str(attacker_msg["body"])
    assert "超限" not in str(attacker_msg["body"])
    assert loser_notice["manor"] is defender
    assert loser_notice["title"] == "唯一门客失去通知"
    assert "出征途中超限的 333 名护院已自动返还庄园或钱庄" in str(loser_notice["body"])

    # Case 2: solo march auto-recalled
    sent.clear()
    run_recalled = SimpleNamespace(
        is_attacker_victory=True,
        battle_rewards={
            "unique_guest_loss": {
                "guest_name": "吕布",
                "returned_gear_count": 0,
                "recalled_raid_count": 1,
                "returned_troop_count": 200,
            }
        },
        loot_resources={},
        loot_items={},
        attacker_prestige_change=10,
        defender_prestige_change=-20,
        attacker=attacker,
        defender=defender,
        battle_report=report,
    )
    raid_messaging._send_raid_battle_messages(run_recalled)
    assert len(sent) == 3
    attacker_msg2, _defender_msg2, loser_notice2 = sent
    assert "200" not in str(attacker_msg2["body"])
    assert "撤回" not in str(attacker_msg2["body"])
    assert "单独带队的 1 支行军队伍已自动撤回" in str(loser_notice2["body"])
    assert "200 名护院已返还庄园或钱庄" in str(loser_notice2["body"])


@pytest.mark.django_db
def test_full_defensive_raid_process_reconciles_outbound_march_and_notifies_only_loser(manor_factory):
    """End-to-end reproduction of prod Raid#5635 -> Raid#5640 flow across two full process_raid_battle calls."""
    owner, _ = manor_factory(username=_key("e2e_lubu_owner"))
    raider, _ = manor_factory(username=_key("e2e_lubu_raider"))
    target, _ = manor_factory(username=_key("e2e_lubu_target"))
    _ensure_troop_template("arrow_god", "箭神")

    lubu = _claim_lubu(owner)
    lubu.status = GuestStatus.DEPLOYED
    lubu.save(update_fields=["status"])
    companion = _create_companion(owner, level=25)
    lubu_cap = lubu.troop_capacity
    companion_cap = companion.troop_capacity
    dispatched_total = lubu_cap + companion_cap

    # Strong attacker guest for raider so defensive raid reliably defeats owner (owner has no idle defenders).
    raider_guest = _create_companion(raider, level=30)

    now = timezone.now()
    outbound_run = RaidRun.objects.create(
        attacker=owner,
        defender=target,
        status=RaidRun.Status.MARCHING,
        guest_snapshots=build_guest_battle_snapshots([lubu, companion], include_identity=True),
        troop_loadout={"arrow_god": dispatched_total},
        travel_time=60,
        battle_at=now + timedelta(seconds=30),
        return_at=now + timedelta(seconds=90),
    )
    outbound_run.guests.add(lubu, companion)

    defensive_run = RaidRun.objects.create(
        attacker=raider,
        defender=owner,
        status=RaidRun.Status.MARCHING,
        guest_snapshots=build_guest_battle_snapshots([raider_guest], include_identity=True),
        troop_loadout={"arrow_god": raider_guest.troop_capacity},
        travel_time=60,
        battle_at=now - timedelta(seconds=1),
        return_at=now + timedelta(seconds=59),
    )
    defensive_run.guests.add(raider_guest)

    # 1. Defensive loss happens first via full process_raid_battle pipeline.
    combat_battle.process_raid_battle(defensive_run, now=now)
    defensive_run.refresh_from_db()
    outbound_run.refresh_from_db()

    assert defensive_run.status == RaidRun.Status.RETURNING
    assert defensive_run.is_attacker_victory is True
    assert not Guest.objects.filter(pk=lubu.pk).exists()
    assert outbound_run.status == RaidRun.Status.MARCHING
    assert [snap["guest_id"] for snap in outbound_run.guest_snapshots] == [companion.pk]
    assert outbound_run.troop_loadout == {"arrow_god": companion_cap}
    assert _total_stored_troops(owner, "arrow_god") == lubu_cap

    # Verify private notification to owner and zero leakage to raider.
    owner_notice = Message.objects.get(manor=owner, title="唯一门客失去通知")
    assert f"出征途中超限的 {lubu_cap} 名护院已自动返还庄园或钱庄" in owner_notice.body
    raider_messages = list(Message.objects.filter(manor=raider).values_list("body", flat=True))
    assert raider_messages
    assert all("超限" not in body and "行军" not in body for body in raider_messages)

    # 2. Outbound raid arrives later, battles smoothly without BattlePreparationError, and conserves troops on return.
    combat_battle.process_raid_battle(outbound_run, now=now + timedelta(seconds=31))
    outbound_run.refresh_from_db()
    assert outbound_run.status == RaidRun.Status.RETURNING
    assert outbound_run.battle_report is not None

    assert combat_runs.finalize_raid(outbound_run, now=outbound_run.return_at + timedelta(seconds=1)) is True
    outbound_run.refresh_from_db()
    assert outbound_run.status == RaidRun.Status.COMPLETED
    casualties = _extract_raid_troops_lost({"arrow_god": companion_cap}, outbound_run.battle_report).get("arrow_god", 0)
    assert _total_stored_troops(owner, "arrow_god") + casualties == dispatched_total
