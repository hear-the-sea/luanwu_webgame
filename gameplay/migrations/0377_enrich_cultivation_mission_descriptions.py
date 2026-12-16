"""丰富药庐护经、洗髓幽谷、易筋秘境三条修行任务的背景故事简介。"""

from __future__ import annotations

from typing import Any

from django.db import migrations, transaction

MISSION_DESCRIPTION_UPDATES: dict[str, tuple[str, str]] = {
    "yaolu_hujing": (
        "山中药师携经归庐，却被成群盗匪堵住山道。刀客结阵护住匪首，匪首伺机快攻。护送药师脱险，药庐愿以珍藏经卷相赠。",
        (
            "终南山麓雾雨绵绵，济世药庐的老药师入城求得一卷古本《易筋经》手抄，背着竹篓踏上归途，"
            "不料行至青石窄道时，竟遭黑风岭一伙恶匪截杀。匪众觊觎经卷已久，先由重甲刀客死死堵住山腰退路，"
            "匪首则隐于阵后伺机疾袭。若能替老药师杀开血路护送经卷归庐，药庐不仅愿以珍藏抄本相酬，"
            "炉中灵丹与悬崖采得的异果亦愿倾囊相赠。"
        ),
    ),
    "xisui_yougu": (
        "幽谷药香不散，剑客结阵守谷，药师以言语扰敌。闯过守谷人的考验，便可带走谷中修行珍品。只重护甲，未必挡得住药师的攻势。",
        (
            "穿过终南山深处的断云崖，便是一处终年药雾氤氲的隐秘山谷。相传古时有奇人借谷中灵泉洗经伐髓、"
            "脱胎换骨，离去前将炼丹古方与经卷秘藏留于石室，仅许有缘的武林俊杰入谷试剑。"
            "如今守谷剑客列阵于溪畔石桥，幽谷药师则在花雨药香间以巧言妙策扰人心神——单凭蛮力与铁甲硬闯绝难全身而退。"
            "唯有智勇兼备、破开剑阵与药障者，方有资格取走谷中珍藏的洗髓灵药与秘术残卷。"
        ),
    ),
    "yijin_mijing": (
        "古寺深处别有洞天。金刚护法引敌护阵，明心护法诵经伤敌，伏魔护法快攻破阵。胜过三位护法，可获经卷、灵丹与遗留武学。",
        (
            "少室古寺后山藏有一座尘封百年的石窟禅院，每逢月朔禅钟自鸣，方露通往「易筋秘境」的石阶。"
            "传闻达摩东渡后留下的真经孤本与历代高僧参悟的绝学皆封存于此，外人不得擅入。"
            "石窟之内，三位护法各镇一关：金刚护法不动如山，专引锋芒护持阵脚；明心护法拈花诵禅，字字如雷直击神识；"
            "伏魔护法身如流电，专候破绽雷霆一击。唯有在拳圣护寺大阵前扛住攻守连环、力挫三尊护法，"
            "方能承接古寺秘藏的厚重经卷、洗髓异果与失传绝学。"
        ),
    ),
}


def _sync_mission_descriptions(apps: Any, schema_editor: Any, *, reverse: bool) -> None:
    database = schema_editor.connection.alias
    MissionTemplate = apps.get_model("gameplay", "MissionTemplate")
    value_idx = 0 if reverse else 1

    with transaction.atomic(using=database):
        rows = list(MissionTemplate.objects.using(database).filter(key__in=MISSION_DESCRIPTION_UPDATES).order_by("id"))
        to_update = []
        for mission in rows:
            target_description = MISSION_DESCRIPTION_UPDATES[mission.key][value_idx]
            if mission.description != target_description:
                mission.description = target_description
                to_update.append(mission)
        if to_update:
            MissionTemplate.objects.using(database).bulk_update(to_update, ["description"], batch_size=50)


def apply_cultivation_mission_descriptions(apps: Any, schema_editor: Any) -> None:
    _sync_mission_descriptions(apps, schema_editor, reverse=False)


def revert_cultivation_mission_descriptions(apps: Any, schema_editor: Any) -> None:
    _sync_mission_descriptions(apps, schema_editor, reverse=True)


class Migration(migrations.Migration):
    dependencies = [
        ("gameplay", "0376_polish_item_descriptions"),
    ]

    operations = [
        migrations.RunPython(
            apply_cultivation_mission_descriptions,
            revert_cultivation_mission_descriptions,
            atomic=True,
        ),
    ]
