"""防御生命系数由 40 调升至 50 时，已有门客按原比例同步保留生命值。"""

from __future__ import annotations

from django.db import migrations

OLD_DEFENSE_TO_HP = 40
NEW_DEFENSE_TO_HP = 50
MILITARY_LEVEL_HP_GAIN = 70
CIVIL_LEVEL_HP_GAIN = 50
DEFAULT_LEVEL_HP_GAIN = 60
HP_FLOOR = 200
BATCH_SIZE = 500


def _level_hp_gain(archetype: str) -> int:
    if archetype == "civil":
        return CIVIL_LEVEL_HP_GAIN
    if archetype == "military":
        return MILITARY_LEVEL_HP_GAIN
    return DEFAULT_LEVEL_HP_GAIN


def _rescale_guest_hp(apps, schema_editor, *, reverse: bool = False) -> None:
    Guest = apps.get_model("guests", "Guest")
    database = schema_editor.connection.alias
    old_def_mult = NEW_DEFENSE_TO_HP if reverse else OLD_DEFENSE_TO_HP
    new_def_mult = OLD_DEFENSE_TO_HP if reverse else NEW_DEFENSE_TO_HP
    guests = (
        Guest.objects.using(database)
        .select_for_update()
        .select_related("template")
        .filter(current_hp__gt=0)
        .only("id", "level", "current_hp", "hp_bonus", "defense_stat", "template__base_hp", "template__archetype")
        .order_by("id")
    )
    pending = []
    for guest in guests.iterator(chunk_size=BATCH_SIZE):
        archetype = str(getattr(guest.template, "archetype", "") or "")
        level_hp = max(0, int(guest.level or 1) - 1) * _level_hp_gain(archetype)
        base_hp = int(guest.template.base_hp) + int(guest.hp_bonus)
        old_max_hp = max(HP_FLOOR, base_hp + int(guest.defense_stat) * old_def_mult) + level_hp
        new_max_hp = max(HP_FLOOR, base_hp + int(guest.defense_stat) * new_def_mult) + level_hp
        if old_max_hp == new_max_hp:
            continue
        current_hp = min(int(guest.current_hp), old_max_hp)
        guest.current_hp = max(1, current_hp * new_max_hp // old_max_hp)
        pending.append(guest)
        if len(pending) >= BATCH_SIZE:
            Guest.objects.using(database).bulk_update(pending, ["current_hp"], batch_size=BATCH_SIZE)
            pending.clear()
    if pending:
        Guest.objects.using(database).bulk_update(pending, ["current_hp"], batch_size=BATCH_SIZE)


def apply_defense_hp_multiplier_50(apps, schema_editor) -> None:
    _rescale_guest_hp(apps, schema_editor, reverse=False)


def revert_defense_hp_multiplier_50(apps, schema_editor) -> None:
    _rescale_guest_hp(apps, schema_editor, reverse=True)


class Migration(migrations.Migration):
    dependencies = [("guests", "0114_guest_guest_hp_rec_cover_idx")]

    operations = [migrations.RunPython(apply_defense_hp_multiplier_50, revert_defense_hp_multiplier_50)]
