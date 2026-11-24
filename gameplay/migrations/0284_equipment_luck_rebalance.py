"""收敛装备运势分布（主产饰品、副产坐骑/器械、少量武器与护甲，头/鞋归零并等价补偿主属性）。"""

from __future__ import annotations

from copy import deepcopy
from importlib import import_module
from typing import Any

from django.db import migrations

from guests.guest_rules import compute_guest_max_hp

_CALIBRATION_275: Any = import_module("gameplay.migrations.0275_equipment_balance_calibration")
STAT_FIELDS: dict[str, str] = dict(_CALIBRATION_275.STAT_FIELDS)
AFFIXES: tuple[str, ...] = tuple(_CALIBRATION_275.AFFIXES)

EQUIPMENT_PAYLOADS: dict[str, dict[str, Any]] = {
    "equip_yanlingmao": {"hp": 200, "defense": 14, "agility": 15, "required_level": 20},
    "equip_huwenkui": {"hp": 240, "defense": 17, "force": 20, "required_level": 20},
    "equip_qingtengguan": {"hp": 220, "defense": 13, "intellect": 19, "required_level": 15},
    "equip_feiyukui": {"hp": 340, "defense": 18, "agility": 19, "required_level": 35},
    "equip_yunwenkui": {"hp": 340, "defense": 18, "intellect": 32, "required_level": 30},
    "equip_jiaodoushitoukui": {
        "hp": 360,
        "defense": 29,
        "force": 22,
        "set_key": "jiaodoushi_set",
        "set_description": "角斗士套装",
        "set_bonus": {"pieces": 4, "bonus": {"hp": 300, "defense": 12, "force": 28, "agility": 15}},
        "required_level": 35,
    },
    "equip_xiaoweitoukui": {
        "hp": 340,
        "defense": 22,
        "force": 19,
        "troop_capacity": 15,
        "set_key": "xiaowei_set",
        "set_description": "校尉套装",
        "set_bonus": {"pieces": 4, "bonus": {"hp": 220, "defense": 8, "force": 22, "troop_capacity": 30}},
        "required_level": 30,
    },
    "equip_hantiekui": {"hp": 320, "defense": 28, "intellect": 17, "required_level": 40},
    "equip_fenglingguan": {
        "hp": 420,
        "defense": 28,
        "intellect": 44,
        "set_key": "fengling_set",
        "set_description": "凤翎套装",
        "set_bonus": {"pieces": 3, "bonus": {"intellect": 40, "luck": 20}},
        "required_level": 55,
    },
    "equip_xuanwukui": {
        "hp": 480,
        "defense": 40,
        "intellect": 24,
        "set_key": "xuanwu_set",
        "set_description": "玄武套装",
        "set_bonus": {"pieces": 4, "bonus": {"hp": 220, "defense": 40, "force": 12}},
        "required_level": 55,
    },
    "equip_qilinkui": {
        "hp": 400,
        "defense": 33,
        "force": 32,
        "set_key": "qilin_set",
        "set_description": "麒麟套装",
        "set_bonus": {"pieces": 4, "bonus": {"hp": 320, "force": 28, "agility": 12, "luck": 20}},
        "required_level": 55,
    },
    "equip_taixudiguan": {"hp": 480, "defense": 34, "intellect": 68, "required_level": 75},
    "equip_longhuangguan": {
        "hp": 420,
        "defense": 28,
        "intellect": 44,
        "agility": 15,
        "troop_capacity": 40,
        "required_level": 65,
    },
    "equip_diwangkui": {
        "hp": 480,
        "defense": 38,
        "force": 54,
        "agility": 10,
        "troop_capacity": 20,
        "required_level": 80,
    },
    "equip_shapijia": {"hp": 200, "defense": 14, "force": 9, "agility": 4, "required_level": 10},
    "equip_yunwenfayi": {"hp": 420, "defense": 14, "intellect": 35, "required_level": 25},
    "equip_wujinjia": {"hp": 380, "defense": 25, "force": 24, "required_level": 30},
    "equip_tianjidaopao": {"hp": 420, "defense": 20, "intellect": 48, "required_level": 45},
    "equip_tiancanbaoyi": {"hp": 500, "defense": 29, "agility": 18, "required_level": 60},
    "equip_qilinjia": {
        "hp": 500,
        "defense": 34,
        "force": 28,
        "set_key": "qilin_set",
        "set_description": "麒麟套装",
        "set_bonus": {"pieces": 4, "bonus": {"hp": 320, "force": 28, "agility": 12, "luck": 20}},
        "required_level": 55,
    },
    "equip_tianquankaijia": {"hp": 680, "defense": 48, "troop_capacity": 14, "required_level": 55},
    "equip_yuhengkaijia": {"hp": 540, "defense": 32, "force": 20, "intellect": 20, "required_level": 55},
    "equip_tianshukaijia": {"hp": 700, "defense": 36, "force": 20, "required_level": 55},
    "equip_jinsirujia": {"hp": 520, "defense": 24, "agility": 20, "luck": 24, "required_level": 70},
    "equip_hundunlongpao": {"hp": 620, "defense": 32, "intellect": 70, "agility": 12, "required_level": 65},
    "equip_shuduanbaijinpao": {"hp": 460, "defense": 22, "force": 26, "agility": 20, "luck": 16, "required_level": 75},
    "equip_ruanweijia": {"hp": 680, "defense": 48, "force": 14, "agility": 12, "required_level": 80},
    "equip_zhuyelu": {"hp": 160, "defense": 11, "agility": 21, "required_level": 15},
    "equip_youxiaxue": {"hp": 220, "defense": 5, "force": 9, "agility": 21, "required_level": 20},
    "equip_tayunxue": {"hp": 120, "defense": 2, "intellect": 15, "agility": 18, "required_level": 15},
    "equip_yingxingxue": {"hp": 220, "defense": 4, "force": 8, "intellect": 10, "agility": 30, "required_level": 25},
    "equip_jinlinxue": {"hp": 280, "defense": 19, "force": 18, "agility": 21, "required_level": 40},
    "equip_liekongxue": {"hp": 260, "defense": 11, "force": 30, "agility": 26, "required_level": 45},
    "equip_huxianxie": {
        "hp": 280,
        "defense": 13,
        "intellect": 34,
        "agility": 23,
        "set_key": "huxian_set",
        "set_description": "狐仙套装",
        "set_bonus": {"pieces": 3, "bonus": {"hp": 220, "intellect": 45, "luck": 15}},
        "required_level": 50,
    },
    "equip_shenxingxue": {"hp": 360, "defense": 22, "force": 20, "agility": 46, "required_level": 80},
    "equip_tatianxue": {"hp": 340, "defense": 14, "force": 40, "agility": 36, "required_level": 70},
    "equip_wujixingxue": {"hp": 380, "defense": 20, "intellect": 48, "agility": 30, "required_level": 75},
    "equip_chiyouzhanxue": {
        "hp": 220,
        "defense": 24,
        "force": 34,
        "agility": 34,
        "troop_capacity": 22,
        "required_level": 75,
    },
    "equip_zhuidian": {"hp": 240, "defense": 6, "force": 10, "agility": 27, "required_level": 40},
    "equip_jueying": {"hp": 340, "defense": 16, "force": 14, "agility": 29, "required_level": 45},
    "equip_zhaohuangfeidian": {"hp": 300, "defense": 14, "force": 24, "agility": 28, "required_level": 50},
    "equip_shendiao": {"hp": 380, "defense": 20, "force": 38, "agility": 22, "required_level": 80},
    "equip_shandianqiulongju": {"hp": 340, "defense": 12, "force": 32, "agility": 40, "required_level": 80},
    "equip_xuanwujigui": {
        "hp": 450,
        "defense": 18,
        "force": 12,
        "agility": 4,
        "troop_stat_bonus": {"qiang": {"attack_pct": 0.005, "defense_pct": 0.005, "hp_pct": 0.005}},
        "required_level": 60,
    },
    "equip_chixiaojifeng": {
        "hp": 440,
        "defense": 10,
        "force": 38,
        "agility": 12,
        "troop_stat_bonus": {"gong": {"attack_pct": 0.015}},
        "required_level": 75,
    },
    "equip_changjian": {"hp": 120, "force": 14, "intellect": 4, "agility": 2, "required_level": 5},
    "equip_jingtiedao": {"hp": 140, "defense": 3, "force": 22, "agility": 3, "required_level": 15},
    "equip_tongchangdao": {"hp": 160, "defense": 8, "force": 19, "intellect": 4, "required_level": 20},
    "equip_nohara_pan": {
        "hp": 280,
        "defense": 18,
        "force": 32,
        "agility": 8,
        "set_key": "kasukabe_defense_set",
        "set_description": "春日部防卫队",
        "set_bonus": [
            {"pieces": 2, "bonus": {"defense": 15, "attack": 20}},
            {"pieces": 4, "bonus": {"hp": 400, "agility": 15, "luck": 10}},
        ],
        "required_level": 25,
    },
    "equip_junzijian": {"hp": 200, "defense": 10, "force": 26, "intellect": 40, "required_level": 40},
    "equip_qinglongdao": {
        "hp": 360,
        "defense": 4,
        "force": 35,
        "intellect": 29,
        "set_key": "sixiang_set",
        "set_description": "四象套装",
        "set_bonus": {"pieces": 4, "bonus": {"hp": 300, "force": 25, "intellect": 25, "agility": 15}},
        "required_level": 35,
    },
    "equip_yuanyangdao": {"hp": 320, "force": 54, "intellect": 36, "agility": 12, "required_level": 60},
    "equip_tulongdao": {"hp": 460, "defense": 6, "force": 76, "required_level": 60},
    "equip_xiuhuazhen": {"hp": 140, "force": 34, "agility": 28, "required_level": 55},
    "equip_qixingjian": {"hp": 280, "defense": 18, "force": 24, "intellect": 56, "agility": 8, "required_level": 45},
    "equip_qilindao": {
        "hp": 380,
        "defense": 18,
        "force": 64,
        "set_key": "qilin_set",
        "set_description": "麒麟套装",
        "set_bonus": {"pieces": 4, "bonus": {"hp": 320, "force": 28, "agility": 12, "luck": 20}},
        "required_level": 55,
    },
    "equip_yuxiao": {"hp": 240, "intellect": 64, "agility": 18, "required_level": 60},
    "equip_libiegou": {"hp": 180, "defense": 11, "force": 50, "agility": 14, "required_level": 50},
    "equip_duoqinghuan": {"hp": 300, "defense": 18, "force": 44, "intellect": 42, "agility": 6, "required_level": 45},
    "equip_jinshezui": {"hp": 160, "force": 38, "intellect": 36, "agility": 20, "required_level": 55},
    "equip_yuanyuewandao": {"hp": 220, "force": 58, "intellect": 24, "agility": 24, "required_level": 80},
    "equip_zhuxianjian": {"hp": 280, "defense": 12, "intellect": 102, "agility": 12, "required_level": 80},
    "equip_xuanyuanjian": {
        "hp": 380,
        "defense": 18,
        "force": 66,
        "intellect": 26,
        "agility": 14,
        "troop_capacity": 36,
        "required_level": 80,
    },
    "equip_dagoubang": {"hp": 340, "defense": 30, "force": 56, "agility": 18, "required_level": 70},
    "equip_changshengjian": {"hp": 500, "defense": 30, "intellect": 64, "agility": 10, "required_level": 80},
    "equip_panlonggun": {
        "hp": 460,
        "defense": 31,
        "force": 74,
        "agility": 4,
        "troop_capacity": 34,
        "required_level": 65,
    },
    "equip_yitianjian": {
        "hp": 380,
        "defense": 20,
        "force": 62,
        "intellect": 34,
        "agility": 14,
        "troop_capacity": 12,
        "required_level": 65,
    },
    "equip_tuwujian": {"hp": 180, "defense": 4, "force": 81, "intellect": 6, "agility": 10, "required_level": 65},
    "equip_yupei": {"hp": 180, "defense": 6, "troop_capacity": 32, "required_level": 15},
    "equip_hushenfu": {"hp": 160, "defense": 17, "force": 8, "required_level": 20},
    "equip_taomujian": {"hp": 60, "defense": 12, "intellect": 19, "required_level": 15},
    "equip_longwenyupei": {"hp": 200, "defense": 8, "force": 20, "troop_capacity": 40, "required_level": 30},
    "equip_lingwenyubi": {"hp": 260, "defense": 13, "intellect": 35, "required_level": 30},
    "equip_huyaxianglian": {"hp": 300, "force": 34, "agility": 4, "required_level": 25},
    "equip_shenghuoling": {"hp": 320, "defense": 8, "intellect": 40, "troop_capacity": 58, "required_level": 50},
    "equip_xuanmingdeng": {"hp": 260, "defense": 4, "intellect": 58, "agility": 8, "required_level": 55},
    "equip_tianyinguqin": {"hp": 280, "intellect": 39, "agility": 13, "required_level": 45},
    "equip_xuanwuyufu": {"hp": 500, "defense": 36, "intellect": 26, "required_level": 60},
    "equip_shangshanfaeling": {
        "hp": 340,
        "defense": 22,
        "force": 46,
        "agility": 12,
        "troop_capacity": 32,
        "required_level": 70,
    },
    "equip_shanheshejitu": {
        "hp": 380,
        "defense": 14,
        "intellect": 36,
        "agility": 14,
        "troop_capacity": 60,
        "required_level": 75,
    },
    "equip_xiaomaolv": {"hp": 80, "defense": 5, "agility": 10, "luck": 6, "required_level": 5},
    "equip_taxuema": {"defense": 5, "agility": 23, "luck": 12, "required_level": 10},
    "equip_bailongju": {"hp": 220, "defense": 16, "agility": 18, "luck": 18, "required_level": 35},
    "equip_dilu": {"hp": 360, "defense": 28, "agility": 13, "luck": 22, "required_level": 60},
    "equip_qingshuanglu": {"hp": 240, "defense": 10, "intellect": 24, "agility": 19, "luck": 24, "required_level": 55},
    "equip_jinjingbailongju": {
        "hp": 280,
        "defense": 22,
        "agility": 20,
        "luck": 24,
        "troop_capacity": 40,
        "required_level": 80,
    },
    "equip_qilin": {"hp": 420, "defense": 28, "intellect": 24, "agility": 18, "luck": 32, "required_level": 65},
    "equip_qingji": {
        "agility": 16,
        "luck": 12,
        "troop_stat_bonus": {"jian": {"attack_pct": 0.01}},
        "required_level": 25,
    },
    "equip_taotieding": {
        "hp": 450,
        "defense": 15,
        "force": 18,
        "intellect": 24,
        "luck": 14,
        "troop_stat_bonus": {
            "dao": {"attack_pct": 0.0025, "defense_pct": 0.0025, "hp_pct": 0.0025},
            "qiang": {"attack_pct": 0.0025, "defense_pct": 0.0025, "hp_pct": 0.0025},
            "jian": {"attack_pct": 0.0025, "defense_pct": 0.0025, "hp_pct": 0.0025},
            "quan": {"attack_pct": 0.0025, "defense_pct": 0.0025, "hp_pct": 0.0025},
            "gong": {"attack_pct": 0.0025, "defense_pct": 0.0025, "hp_pct": 0.0025},
            "scout": {"attack_pct": 0.0025, "defense_pct": 0.0025, "hp_pct": 0.0025},
        },
        "required_level": 55,
    },
    "equip_muniuliuma": {
        "hp": 300,
        "intellect": 24,
        "agility": 12,
        "luck": 16,
        "troop_stat_bonus": {
            "dao": {"hp_pct": 0.005},
            "qiang": {"hp_pct": 0.005},
            "jian": {"hp_pct": 0.005},
            "quan": {"hp_pct": 0.005},
            "gong": {"hp_pct": 0.005},
            "scout": {"hp_pct": 0.005},
        },
        "required_level": 45,
    },
    "equip_mojiajiguanren": {
        "hp": 450,
        "defense": 12,
        "force": 25,
        "intellect": 25,
        "agility": 12,
        "luck": 18,
        "troop_stat_bonus": {
            "dao": {"attack_pct": 0.005, "defense_pct": 0.005, "hp_pct": 0.005},
            "qiang": {"attack_pct": 0.005, "defense_pct": 0.005, "hp_pct": 0.005},
            "jian": {"attack_pct": 0.005, "defense_pct": 0.005, "hp_pct": 0.005},
            "quan": {"attack_pct": 0.005, "defense_pct": 0.005, "hp_pct": 0.005},
            "gong": {"attack_pct": 0.005, "defense_pct": 0.005, "hp_pct": 0.005},
            "scout": {"attack_pct": 0.005, "defense_pct": 0.005, "hp_pct": 0.005},
        },
        "required_level": 80,
    },
    "equip_feiyuan": {
        "hp": 450,
        "intellect": 26,
        "agility": 12,
        "luck": 22,
        "troop_stat_bonus": {
            "dao": {"attack_pct": 0.005},
            "qiang": {"attack_pct": 0.005},
            "jian": {"attack_pct": 0.005},
            "quan": {"attack_pct": 0.005},
            "gong": {"attack_pct": 0.005},
            "scout": {"attack_pct": 0.005},
        },
        "required_level": 65,
    },
    "equip_shufazijinkuan": {
        "hp": 360,
        "defense": 18,
        "force": 44,
        "agility": 12,
        "set_key": "lvbu_set",
        "set_description": "吕布套装",
        "set_bonus": {
            "pieces": 4,
            "bonus": {},
            "combat_effects": [
                {
                    "type": "set_counter",
                    "chance": 0.4,
                    "damage_multiplier": 6.5,
                    "scale_stat": "force",
                    "use_defense": True,
                    "melee_only": True,
                    "max_per_action": 1,
                    "log_name": "无双反击",
                }
            ],
            "effect_description": "近战受击有40%概率以6.5倍武力反击",
        },
        "required_level": 75,
    },
    "equip_hanxuebaoma": {"hp": 420, "defense": 18, "agility": 32, "troop_capacity": 18, "required_level": 70},
    "equip_guanxingdeng": {"hp": 380, "intellect": 18, "luck": 18, "required_level": 35},
    "equip_kuileimuren": {
        "hp": 320,
        "defense": 12,
        "force": 20,
        "intellect": 20,
        "troop_stat_bonus": {"qiang": {"hp_pct": 0.01}},
        "required_level": 40,
    },
    "equip_changqiang": {"hp": 160, "force": 9, "troop_capacity": 15, "required_level": 1},
}


def apply_equipment_luck_rebalance(apps: Any, schema_editor: Any) -> None:
    database = schema_editor.connection.alias
    ItemTemplate = apps.get_model("gameplay", "ItemTemplate")
    Manor = apps.get_model("gameplay", "Manor")
    GearTemplate = apps.get_model("guests", "GearTemplate")
    GearItem = apps.get_model("guests", "GearItem")
    Guest = apps.get_model("guests", "Guest")

    # 保持与 0275/0278/0279 一致的锁顺序：庄园 -> 模板 -> 门客装备 -> 门客。
    list(Manor.objects.using(database).select_for_update().order_by("pk").values_list("pk", flat=True))

    bases: dict[str, Any] = {}
    payloads: dict[str, dict[str, Any]] = {}
    for item in (
        ItemTemplate.objects.using(database).select_for_update().filter(key__in=EQUIPMENT_PAYLOADS).order_by("pk")
    ):
        payload = deepcopy(EQUIPMENT_PAYLOADS[item.key])
        if item.effect_payload != payload:
            item.effect_payload = payload
            item.save(using=database, update_fields=["effect_payload"])
        bases[item.key] = item
        payloads[item.key] = payload

    limit = ItemTemplate._meta.get_field("key").max_length or 50
    variants = {
        _CALIBRATION_275._affix_key(key, affix, limit): (base, affix)
        for key, base in bases.items()
        for affix in AFFIXES
    }
    for key, (base, affix) in variants.items():
        payloads[key] = _CALIBRATION_275._affix_payload(base, affix)

    for item in ItemTemplate.objects.using(database).select_for_update().filter(key__in=variants).order_by("pk"):
        payload = payloads[item.key]
        if item.effect_payload != payload:
            item.effect_payload = payload
            item.save(using=database, update_fields=["effect_payload"])

    changes: dict[int, tuple[Any, dict[str, int]]] = {}
    for template in GearTemplate.objects.using(database).select_for_update().filter(key__in=payloads).order_by("pk"):
        payload = payloads[template.key]
        stats = {stat: int(payload[stat]) for stat in STAT_FIELDS if stat in payload}
        if template.extra_stats != stats:
            changes[template.pk] = (template, stats)

    if not changes:
        return

    affected_gears = list(
        GearItem.objects.using(database)
        .select_for_update()
        .filter(template_id__in=changes, guest_id__isnull=False)
        .order_by("pk")
    )
    guest_ids = {gear.guest_id for gear in affected_gears}
    guests: dict[int, Any] = {
        guest.pk: guest
        for guest in Guest.objects.using(database)
        .select_for_update()
        .filter(pk__in=guest_ids)
        .select_related("template")
        .order_by("pk")
    }
    was_full_hp = {pk: int(guest.current_hp) >= compute_guest_max_hp(guest) for pk, guest in guests.items()}
    updates: dict[int, set[str]] = {pk: set() for pk in guests}

    for gear in affected_gears:
        guest = guests[gear.guest_id]
        template, new_stats = changes[gear.template_id]
        old_stats = template.extra_stats or {}
        for stat, field in STAT_FIELDS.items():
            delta = new_stats.get(stat, 0) - int(old_stats.get(stat, 0))
            if delta:
                setattr(guest, field, max(0, int(getattr(guest, field)) + delta))
                updates[guest.pk].add(field)

    for template, new_stats in changes.values():
        template.extra_stats = new_stats
        template.save(using=database, update_fields=["extra_stats"])

    for pk, guest in guests.items():
        maximum_hp = compute_guest_max_hp(guest)
        if was_full_hp[pk] and int(guest.current_hp) != maximum_hp:
            guest.current_hp = maximum_hp
            updates[pk].add("current_hp")
        elif int(guest.current_hp) > maximum_hp:
            guest.current_hp = maximum_hp
            updates[pk].add("current_hp")
        if updates[pk]:
            guest.save(using=database, update_fields=sorted(updates[pk]))


class Migration(migrations.Migration):
    dependencies = [
        ("gameplay", "0283_boss_hp_callback"),
    ]

    operations = [
        migrations.RunPython(apply_equipment_luck_rebalance, migrations.RunPython.noop, atomic=True),
    ]
