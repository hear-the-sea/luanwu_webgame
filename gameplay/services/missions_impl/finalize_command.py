from __future__ import annotations

from typing import Any

from django.db import transaction
from django.utils import timezone


def finalize_mission_run(
    run: Any,
    *,
    now=None,
    load_locked_mission_run,
    build_defense_report_if_needed,
    extract_report_guest_state,
    select_guests_for_finalize,
    prepare_guest_updates_for_finalize,
    mark_run_completed,
    apply_city_defense_battle_damage,
    apply_defender_troop_losses,
    return_attacker_troops_after_mission,
    apply_mission_rewards_if_won,
    create_mission_report_message,
    notify_mission_report,
) -> bool:
    from guests.models import Guest

    from .. import qiannv

    now = now or timezone.now()

    with transaction.atomic():
        locked_run = load_locked_mission_run(run.pk)
        if not locked_run or locked_run.status == locked_run.Status.COMPLETED:
            return False

        story = qiannv.prepare_settlement(locked_run)
        report = build_defense_report_if_needed(locked_run)
        player_side = "defender" if locked_run.mission.is_defense else "attacker"

        hp_updates, defeated_guest_ids, participant_ids = extract_report_guest_state(report, player_side)
        guests = select_guests_for_finalize(locked_run, report, participant_ids)
        guests_to_update, update_fields = prepare_guest_updates_for_finalize(
            guests,
            is_retreating=locked_run.is_retreating,
            defeated_guest_ids=defeated_guest_ids,
            hp_updates=hp_updates,
            now=now,
        )

        if guests_to_update:
            Guest.objects.bulk_update(guests_to_update, update_fields)

        if report and locked_run.mission.is_defense and not locked_run.is_retreating:
            apply_city_defense_battle_damage(
                locked_run.manor,
                getattr(report, "defender_city_defenses", []) or [],
                now=now,
            )

        # 完成出征会清空快照，先据出发时的阵容和技能判定剧情。
        rescue = story is not None and story.rescue_run_id == locked_run.pk
        if story:
            qiannv.settle_story(locked_run, report, story, participant_ids - defeated_guest_ids)
        mark_run_completed(locked_run, now)

        if report and not locked_run.is_retreating:
            from gameplay.services.qixi_magpie import (
                QIUXI_MISSION_KEY,
                QIXI_MAGPIE_DEFAULT_PER_TRIGGER,
                QIXI_MAGPIE_QIUXI_PER_TRIGGER,
                record_qixi_magpie_progress_from_report,
            )

            per_trigger = (
                QIXI_MAGPIE_QIUXI_PER_TRIGGER
                if str(getattr(locked_run.mission, "key", "") or "") == QIUXI_MISSION_KEY
                else QIXI_MAGPIE_DEFAULT_PER_TRIGGER
            )
            record_qixi_magpie_progress_from_report(
                report,
                energy_multiplier=0 if rescue else (3 if story else 1),
                per_trigger=per_trigger,
                source_key=f"mission_run:{locked_run.pk}",
                attacker_manor_id=locked_run.manor_id if player_side == "attacker" else None,
                defender_manor_id=locked_run.manor_id if player_side == "defender" else None,
                allowed_sides=(player_side,),
            )

        if (
            report
            and not locked_run.is_retreating
            and getattr(report, "winner", None) == player_side
            and participant_ids
        ):
            from guests.services.loyalty import grant_battle_victory_loyalty

            winning_guests = sorted(
                (guest for guest in guests if getattr(guest, "id", None) in participant_ids),
                key=lambda guest: int(guest.id),
            )
            if winning_guests:
                grant_battle_victory_loyalty(winning_guests)

        if report and locked_run.mission.is_defense and not locked_run.is_retreating:
            apply_defender_troop_losses(locked_run.manor, report)

        return_attacker_troops_after_mission(locked_run, report)
        apply_mission_rewards_if_won(locked_run, report, player_side)

        if create_mission_report_message(locked_run, report):
            transaction.on_commit(lambda: notify_mission_report(locked_run, report))
        return True
