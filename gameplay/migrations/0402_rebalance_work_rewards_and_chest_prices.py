from __future__ import annotations

from django.db import migrations

NEW_WORK_REWARDS = {
    "jiulou": 1500,
    "yiguan": 2100,
    "yizhan": 2700,
    "shuyuan": 3300,
    "chaguan": 3900,
    "matou": 4500,
    "wuguan": 7500,
    "shanghang": 9000,
    "guanfu": 10500,
    "qianzhuang": 12000,
    "biaoju": 16000,
    "jingwumeng": 19000,
    "shenfengyi": 22000,
    "guozijian": 25000,
}

PREVIOUS_WORK_REWARDS = {
    "jiulou": 1000,
    "yiguan": 1500,
    "yizhan": 2000,
    "shuyuan": 2500,
    "chaguan": 3000,
    "matou": 3500,
    "wuguan": 4000,
    "shanghang": 4500,
    "guanfu": 5000,
    "qianzhuang": 5500,
    "biaoju": 6000,
    "jingwumeng": 7000,
    "shenfengyi": 8000,
    "guozijian": 9000,
}

NEW_CHEST_PRICES = {
    "work_chest_small": 8000,
    "work_chest_medium": 18000,
}

PREVIOUS_CHEST_PRICES = {
    "work_chest_small": 5000,
    "work_chest_medium": 15000,
}


def _apply_updates(apps, work_rewards: dict[str, int], chest_prices: dict[str, int]) -> None:
    WorkTemplate = apps.get_model("gameplay", "WorkTemplate")
    ItemTemplate = apps.get_model("gameplay", "ItemTemplate")
    for key, reward_silver in work_rewards.items():
        WorkTemplate.objects.filter(key=key).update(reward_silver=reward_silver)
    for key, price in chest_prices.items():
        ItemTemplate.objects.filter(key=key).update(price=price)


def apply_rebalance(apps, schema_editor) -> None:
    _apply_updates(apps, NEW_WORK_REWARDS, NEW_CHEST_PRICES)


def revert_rebalance(apps, schema_editor) -> None:
    _apply_updates(apps, PREVIOUS_WORK_REWARDS, PREVIOUS_CHEST_PRICES)


class Migration(migrations.Migration):
    dependencies = [
        ("gameplay", "0401_alter_missionrun_scaling_snapshot_and_more"),
    ]

    operations = [
        migrations.RunPython(apply_rebalance, revert_rebalance),
    ]
