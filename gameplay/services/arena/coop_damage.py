from __future__ import annotations

from collections import defaultdict

from battle.report_events import iter_damage_events


def _record_pavilion_escort_coop_damage(
    rows: dict[int, dict[str, int]],
    passive: object,
    *,
    boss_template_key: str,
) -> bool:
    if (
        not isinstance(passive, dict)
        or passive.get("type") != "passive"
        or passive.get("effect") != "长亭相护"
        or not (passive.get("skill_label") == "护持效果" or passive.get("lost"))
    ):
        return False
    if str(passive.get("shared_source_kind") or "direct") not in {"direct", "deferred_counter"}:
        return True
    shared_lost = max(0, int(passive.get("lost", 0) or 0))
    shared_entry_id = passive.get("shared_from_owner_entry_id")
    if not shared_entry_id or shared_lost <= 0:
        return True
    bucket = rows[int(shared_entry_id)]
    bucket["total_damage"] += shared_lost
    if passive.get("protected_template_key") == boss_template_key or passive.get("protected_is_boss"):
        bucket["boss_damage"] += shared_lost
    else:
        bucket["guard_damage"] += shared_lost
    return True


def aggregate_event_damage(rounds: list[dict], *, boss_template_key: str) -> dict[int, dict[str, int]]:
    rows: dict[int, dict[str, int]] = defaultdict(lambda: {"total_damage": 0, "boss_damage": 0, "guard_damage": 0})
    for event in iter_damage_events(rounds):
        if _record_pavilion_escort_coop_damage(rows, event, boss_template_key=boss_template_key):
            continue
        entry_id = event.get("actor_owner_entry_id")
        damage = int(event.get("applied_damage", event.get("damage")) or 0)
        if entry_id and damage > 0:
            bucket = rows[int(entry_id)]
            bucket["total_damage"] += damage
            if event.get("target_template_key") == boss_template_key or event.get("target_is_boss"):
                bucket["boss_damage"] += damage
            else:
                bucket["guard_damage"] += damage
        passive_after = event.get("passive_events_after")
        if isinstance(passive_after, list):
            for passive in passive_after:
                _record_pavilion_escort_coop_damage(rows, passive, boss_template_key=boss_template_key)
    return rows
