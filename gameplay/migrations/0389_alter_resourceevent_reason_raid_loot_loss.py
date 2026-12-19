"""为 ResourceEvent.Reason 新增 RAID_LOOT_LOSS，避免踢馆被掠夺记为运营调整。"""

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("gameplay", "0388_update_sheep_wrath_cooldown_description"),
    ]

    operations = [
        migrations.AlterField(
            model_name="resourceevent",
            name="reason",
            field=models.CharField(
                choices=[
                    ("produce", "自动产出"),
                    ("upgrade_cost", "建筑升级"),
                    ("task_reward", "任务奖励"),
                    ("battle_reward", "战斗掉落"),
                    ("admin_adjust", "运营调整"),
                    ("recruit_cost", "门客招募"),
                    ("training_cost", "门客培养"),
                    ("salary_cost", "门客工资"),
                    ("item_use", "道具使用"),
                    ("bank_exchange", "钱庄兑换"),
                    ("shop_purchase", "商铺购买"),
                    ("shop_sell", "商铺出售"),
                    ("work_reward", "打工报酬"),
                    ("guild_donation", "帮会捐献"),
                    ("market_listing_fee", "交易行挂单手续费"),
                    ("market_purchase", "交易行购买"),
                    ("market_sold", "交易行出售"),
                    ("item_sold", "物品出售"),
                    ("tech_upgrade", "科技升级"),
                    ("city_defense_repair", "城防修复"),
                    ("raid_loot_loss", "踢馆被掠夺"),
                ],
                max_length=32,
            ),
        ),
    ]
