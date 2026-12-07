"""Add support active skills (策印合击, 奇正相生) and their skill books."""

from copy import deepcopy

from django.db import migrations

CEYIN_SKILL_KEY = "ceyin_heji"
CEYIN_BOOK_KEY = "book_ceyin_heji"
QIZHENG_SKILL_KEY = "qizheng_xiangsheng"
QIZHENG_BOOK_KEY = "book_qizheng_xiangsheng"

SKILL_DEFINITIONS = {
    CEYIN_SKILL_KEY: {
        "name": "策印合击",
        "rarity": "purple",
        "description": (
            "识破敌阵破绽，对敌方攻势最盛的门客施加策印，令其2回合内更易成为己方集火目标；"
            "期间每次受到己方门客攻击时至多引爆1层策印（上限4层），额外造成基于施法者智力的策略伤害。"
            "重复施加保留更强印记并补满层数。"
        ),
        "base_power": 100,
        "base_probability": 0.75,
        "kind": "active",
        "status_effect": "",
        "status_probability": 0.0,
        "status_duration": 1,
        "damage_formula": {
            "base": 300,
            "ally": {"intellect": 5.0},
            "enemy": {"defense": 0.15, "intellect": 0.15},
        },
        "passive_config": {
            "active": {
                "support_effect": "ceyin_heji",
                "support_params": {
                    "weight_mult": 10.0,
                    "duration_rounds": 2,
                    "max_charges": 4,
                    "heavy_dr_threshold": 0.7,
                },
            }
        },
        "required_level": 55,
        "required_force": 0,
        "required_intellect": 280,
        "required_defense": 0,
        "required_agility": 120,
        "targets": 1,
    },
    QIZHENG_SKILL_KEY: {
        "name": "奇正相生",
        "rarity": "purple",
        "description": (
            "兵法以正合、以奇胜，施展后进入2回合冷却："
            "为己方除自身外武力或智力最高的门客施加「出奇」（提升运势与伤害，持续2次行动），"
            "同时为己方生命比例最低的门客施加「守正」（所受伤害降低20%，持续2次行动，并立即回复气血）。"
            "己方全场至多各存在1个「出奇」与1个「守正」，已处于「守正」状态的门客不会再次受到守正回血。"
        ),
        "base_power": 100,
        "base_probability": 0.75,
        "kind": "active",
        "status_effect": "",
        "status_probability": 0.0,
        "status_duration": 1,
        "damage_formula": {},
        "passive_config": {
            "active": {
                "support_effect": "qizheng_xiangsheng",
                "cooldown_rounds": 2,
                "support_params": {
                    "duration_actions": 2,
                    "qi_luck_base": 20.0,
                    "qi_luck_int_scale": 0.05,
                    "qi_luck_cap": 50.0,
                    "qi_dmg_base": 0.08,
                    "qi_dmg_int_div": 6000.0,
                    "qi_dmg_cap": 0.18,
                    "zheng_dr_mult": 0.8,
                    "zheng_heal_base": 1200.0,
                    "zheng_heal_int_mult": 10.0,
                    "zheng_heal_hp_cap": 0.16,
                },
            }
        },
        "required_level": 60,
        "required_force": 0,
        "required_intellect": 0,
        "required_defense": 180,
        "required_agility": 0,
        "targets": 1,
    },
}

BOOK_DEFINITIONS = {
    CEYIN_BOOK_KEY: {
        "name": "《策印合击》秘术",
        "description": "记载集火标靶与协同策印之法的谋略秘卷，可供门客研习「策印合击」。",
        "effect_type": "skill_book",
        "category": "guest_growth",
        "subcategory": "skill_book",
        "effect_payload": {"skill_key": CEYIN_SKILL_KEY, "skill_name": "策印合击"},
        "icon": "",
        "rarity": "purple",
        "tradeable": True,
        "default_bound": False,
        "price": 680000,
        "storage_space": 125,
        "is_usable": False,
    },
    QIZHENG_BOOK_KEY: {
        "name": "《奇正相生》秘术",
        "description": "融汇兵家奇正变阵之道的战术秘卷，文武门客皆可研习「奇正相生」。",
        "effect_type": "skill_book",
        "category": "guest_growth",
        "subcategory": "skill_book",
        "effect_payload": {"skill_key": QIZHENG_SKILL_KEY, "skill_name": "奇正相生"},
        "icon": "",
        "rarity": "purple",
        "tradeable": True,
        "default_bound": False,
        "price": 700000,
        "storage_space": 125,
        "is_usable": False,
    },
}


def add_support_active_skills_and_books(apps, schema_editor):
    database = schema_editor.connection.alias
    Skill = apps.get_model("guests", "Skill")
    ItemTemplate = apps.get_model("gameplay", "ItemTemplate")

    for skill_key, defaults in SKILL_DEFINITIONS.items():
        Skill.objects.using(database).update_or_create(key=skill_key, defaults=deepcopy(defaults))

    reference_image = None
    for ref_key in ("book_comrade_command", "book_brahma_true_fire", "book_city_felling_strike"):
        reference = ItemTemplate.objects.using(database).filter(key=ref_key).only("image").first()
        if reference is not None and reference.image:
            reference_image = reference.image.name
            break

    for book_key, defaults in BOOK_DEFINITIONS.items():
        book_defaults = deepcopy(defaults)
        if reference_image:
            book_defaults["image"] = reference_image
        ItemTemplate.objects.using(database).update_or_create(key=book_key, defaults=book_defaults)


class Migration(migrations.Migration):
    dependencies = [
        ("gameplay", "0321_add_arena_ladder_daily_defense_count"),
        ("guests", "0107_add_training_and_recruitment_scan_indexes"),
    ]
    operations = [
        migrations.RunPython(add_support_active_skills_and_books, migrations.RunPython.noop),
    ]
