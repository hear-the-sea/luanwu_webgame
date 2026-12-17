"""同步 33 件物品/装备的 NPC 售卖价修正（修复图纸错配、木质精华与同阶等级倒挂，含词条变体）。"""

from __future__ import annotations

from typing import Any

from django.db import migrations, transaction
from django.db.models import Q

from gameplay.services.equipment_affixes import AFFIX_STAT_KEYS, equipment_affix_key

# item_key: (old_price, new_price)
ITEM_PRICE_UPDATES: dict[str, tuple[int, int]] = {
    # 明确错配项（3 件）
    "blueprint_chiyoujia": (6000, 20000),
    "equip_huangbiaoma": (975, 976),
    "wood_essence": (800, 1200),
    # 绿装同槽位等级倒挂（5 件，不触碰护院招募装备）
    "equip_huwenkui": (2500, 2600),
    "equip_yanlingmao": (2200, 2600),
    "equip_suozijia": (2000, 3000),
    "equip_xuantiejia": (2500, 3000),
    "equip_youxiaxue": (2300, 2500),
    # 蓝装同槽位等级倒挂（9 件）
    "equip_xiaoweitoukui": (5000, 6000),
    "equip_qinglongkui": (5500, 6200),
    "equip_feiyukui": (5600, 6200),
    "equip_langyakui": (5800, 6500),
    "equip_xuantiekui": (6000, 6500),
    "equip_xiaoweikaijia": (6000, 6500),
    "equip_qinglongjia": (6500, 7200),
    "equip_xiaoweichangxue": (5000, 5800),
    "equip_qinglongxue": (5500, 6000),
    # 紫装同槽位等级倒挂（7 件）
    "equip_fenglingguan": (14000, 15000),
    "equip_huxianpao": (15000, 17000),
    "equip_tiancanbaoyi": (16000, 20000),
    "equip_huxianxie": (14000, 16500),
    "equip_tianjilu": (15500, 16500),
    "equip_qilinxue": (16000, 16500),
    "equip_zhurixue": (15000, 18000),
    # 橙装同槽位等级倒挂（9 件）
    "equip_shufazijinkuan": (48000, 55000),
    "equip_diwangkui": (48000, 58000),
    "equip_jinsirujia": (55000, 65000),
    "equip_shuduanbaijinpao": (60000, 65000),
    "equip_longlinzhanjia": (60000, 65000),
    "equip_ruanweijia": (58000, 68000),
    "equip_lvbuzhanxue": (48000, 52000),
    "equip_chiyouzhanxue": (50000, 52000),
    "equip_shenxingxue": (48000, 56000),
}


def _sync_item_sell_price_fixes(apps: Any, schema_editor: Any, *, reverse: bool = False) -> None:
    ItemTemplate = apps.get_model("gameplay", "ItemTemplate")
    database = schema_editor.connection.alias
    value_idx = 0 if reverse else 1

    affix_key_to_base: dict[str, str] = {}
    for base_key in ITEM_PRICE_UPDATES:
        if base_key.startswith("equip_"):
            for affix in AFFIX_STAT_KEYS:
                affix_key_to_base[equipment_affix_key(base_key, affix)] = base_key

    target_keys = set(ITEM_PRICE_UPDATES) | set(affix_key_to_base)

    with transaction.atomic(using=database):
        candidates = list(
            ItemTemplate.objects.using(database)
            .select_for_update()
            .filter(Q(key__in=target_keys) | Q(effect_type__startswith="equip_"))
            .order_by("id")
        )
        to_update = []
        for template in candidates:
            template_key = str(template.key)
            target_pair = ITEM_PRICE_UPDATES.get(template_key)
            if target_pair is None:
                mapped_base = affix_key_to_base.get(template_key)
                if mapped_base is not None:
                    target_pair = ITEM_PRICE_UPDATES.get(mapped_base)
            if target_pair is None:
                payload = template.effect_payload if isinstance(template.effect_payload, dict) else {}
                base_key = str(payload.get("equipment_base_key") or "")
                target_pair = ITEM_PRICE_UPDATES.get(base_key)
            if target_pair is None:
                continue
            target_price = target_pair[value_idx]
            if int(template.price or 0) != target_price:
                template.price = target_price
                to_update.append(template)
        if to_update:
            ItemTemplate.objects.using(database).bulk_update(to_update, ["price"])


def apply_item_sell_price_fixes(apps: Any, schema_editor: Any) -> None:
    _sync_item_sell_price_fixes(apps, schema_editor, reverse=False)


def revert_item_sell_price_fixes(apps: Any, schema_editor: Any) -> None:
    _sync_item_sell_price_fixes(apps, schema_editor, reverse=True)


class Migration(migrations.Migration):
    dependencies = [
        ("gameplay", "0382_rebalance_literary_equipment"),
    ]

    operations = [
        migrations.RunPython(
            apply_item_sell_price_fixes,
            revert_item_sell_price_fixes,
            atomic=True,
        ),
    ]
