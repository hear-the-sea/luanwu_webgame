"""同步 32 件护院招募装备基准参考价（支持交易行定价与自产经济闭环）。"""

from __future__ import annotations

from typing import Any

from django.db import migrations, transaction

# item_key: (old_price, new_price)
TROOP_GEAR_PRICE_UPDATES: dict[str, tuple[int, int]] = {
    "equip_baihongkui": (3000, 820),
    "equip_baoweiqiang": (300, 210),
    "equip_bumao": (100, 70),
    "equip_bupao": (100, 70),
    "equip_buxie": (100, 70),
    "equip_changgong": (100, 70),
    "equip_changjian": (300, 210),
    "equip_changqiang": (100, 70),
    "equip_dakandao": (300, 210),
    "equip_duandao": (100, 70),
    "equip_duanjian": (100, 70),
    "equip_duanmajian": (1500, 820),
    "equip_fanqugong": (300, 210),
    "equip_gangpianxue": (800, 620),
    "equip_housipao": (800, 620),
    "equip_hutoumao": (800, 620),
    "equip_jicibian": (800, 210),
    "equip_jingtiedao": (1500, 820),
    "equip_jiulonggangbian": (1500, 620),
    "equip_mingshejiebian": (3000, 820),
    "equip_niupibian": (300, 70),
    "equip_pansheqiang": (1500, 820),
    "equip_qingmangjian": (800, 620),
    "equip_shapijia": (1500, 820),
    "equip_shenbigong": (1500, 820),
    "equip_shengpijia": (300, 210),
    "equip_tietaigong": (800, 620),
    "equip_tieyekui": (800, 210),
    "equip_tongchangdao": (800, 620),
    "equip_yangpixue": (300, 210),
    "equip_yanyuxue": (1500, 820),
    "equip_yulindin": (1500, 620),
}


def _sync_troop_gear_prices(apps: Any, schema_editor: Any, *, reverse: bool = False) -> None:
    ItemTemplate = apps.get_model("gameplay", "ItemTemplate")
    database = schema_editor.connection.alias
    value_idx = 0 if reverse else 1

    with transaction.atomic(using=database):
        candidates = list(
            ItemTemplate.objects.using(database)
            .select_for_update()
            .filter(effect_type__startswith="equip_")
            .order_by("id")
        )
        to_update = []
        for template in candidates:
            target_pair = TROOP_GEAR_PRICE_UPDATES.get(str(template.key))
            if target_pair is None:
                payload = template.effect_payload if isinstance(template.effect_payload, dict) else {}
                base_key = str(payload.get("equipment_base_key") or "")
                target_pair = TROOP_GEAR_PRICE_UPDATES.get(base_key)
            if target_pair is None:
                continue
            target_price = target_pair[value_idx]
            if int(template.price or 0) != target_price:
                template.price = target_price
                to_update.append(template)
        if to_update:
            ItemTemplate.objects.using(database).bulk_update(to_update, ["price"])


def apply_troop_gear_prices(apps: Any, schema_editor: Any) -> None:
    _sync_troop_gear_prices(apps, schema_editor, reverse=False)


def revert_troop_gear_prices(apps: Any, schema_editor: Any) -> None:
    _sync_troop_gear_prices(apps, schema_editor, reverse=True)


class Migration(migrations.Migration):
    dependencies = [
        ("gameplay", "0371_accelerate_troop_recruitment_and_training_ground"),
    ]

    operations = [
        migrations.RunPython(
            apply_troop_gear_prices,
            revert_troop_gear_prices,
            atomic=True,
        ),
    ]
