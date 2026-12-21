"""玩家文案迁移须与配置一致，且不改动战斗、奖励与玩家库存。"""

from copy import deepcopy
from importlib import import_module
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from django.apps import apps
from django.db import connection

from core.game_data.item_catalog import load_item_templates_payload
from gameplay.models import InventoryItem, ItemTemplate, MissionRun, MissionTemplate

rules = import_module("gameplay.migrations.0242_player_facing_mission_item_copy")
polish_376 = import_module("gameplay.migrations.0376_polish_item_descriptions")
DATA = Path(__file__).resolve().parents[1] / "data"
# 后续文案润色在迁移 0242/0376 之后继续更新了少量任务与道具说明，这里记录现行 YAML 文案覆盖。
CURRENT_MISSION_COPY_OVERRIDES = {
    "wagangzhai_nixi": (
        "上一次各庄园联手扫荡瓦岗寨时，正值瓦岗五虎外出，翟让和程咬金输得并不服气。"
        "为证明瓦岗寨的实力，翟让率领秦叔宝、单雄信、王伯当、罗成、程咬金，携两千四百名山寨喽啰前来寻衅。"
        "这一次，战场就在你的庄园，请加强防御设施，让门客和护院做好迎敌准备。\n"
    ),
    "jiguan_chuniao": (
        "话说江家堡被仇家围攻，四面受敌，堡内粮草只能维持3天生计，突围的任务迫在眉睫。"
        "堡主曾派壮丁驾快马送信求救，可惜都遭遇埋伏。管家之子江犁墨献上自制的木结构机关雏鸟。"
        "其鸟可避弓矢，自动飞达目的地。江家堡靠此木鸟最终送出求救信号，得盟友支援解困。"
        "后来此鸟被奉为堡内“幸运鸟”，经改造后功能更强大，已成为江家堡著名的机关武器之一。\n\n"
        "如今黑衣人又率兵来到堡外，江家堡再度告急。请庄园主率众击退来敌，护住堡中百姓与机关技艺。\n"
    ),
    "taozi_fenban": (
        "终南山为道教发祥地之一。据传，周康王时，函谷关关令尹喜，在山中结草为楼，每日登草楼观星望气。"
        "一日圣人老子经过此关，尹喜忙把老子请到楼观，执弟子礼，请其讲经著书。"
        "老子为尹喜讲授《道德经》五千言后飘然而去。传说今日楼观台的说经台就是当年老子讲经之处。"
        "道教产生后，尊老子为道祖，尹喜为文始真人，奉《道德经》为根本经典。"
        "于是终南山上的楼观成了“天下道林张本之地”。\n\n"
        "日后在山上修行的道士们在山下种了一片桃林。一方面种桃树可以修身养性、锻炼身体，"
        "这桃树还是道士们除妖降魔的利器桃木剑的主要材料；而且这道家圣地的桃林结的桃子也不普通，"
        "是三年开花三年结果的“仙桃”，吃了它不仅功力倍增，练起功来更是事半功倍。"
        "因此这山下的桃林对于道士们来说十分重要。\n\n"
        "众多孤魂野鬼也盯上了这片桃林，企图占据道士们取材制剑的地方。"
        "道士几次驱逐妖怪，皆因寡不敌众败下阵来，只得向各大庄园发信求援。"
        "请庄园主率门客清除林中鬼魅，护住桃林。作为回报，道士们备下了分桃宝箱，开启后可获得15个经验桃子。\n"
    ),
    "zhanlong_wuhu_shizhen": (
        "自长坂一别，岁月流转，蜀中五虎如今已齐聚军前。庄园主昔日在燕山护民、长坂接应的经历，经赵云举荐传入刘备耳中。"
        "一封演武邀书送到庄园，邀众门客入营会武，也请庄园主当面谈一谈乱世之中如何待人、如何用人。\n\n"
        "演武场上，关羽按刀镇住阵脚，张飞持矛蓄势，赵云银枪穿阵，马超策马游走，黄忠在后方搭箭观阵。"
        "五人各有所长，彼此照应：重刀可破甲，蛇矛伺机重击，银枪横扫三人、专击负伤之敌，快马横扫三人，强弓专寻伤处。"
        "赵云虽是旧识，今日仍将亲自入阵，检验庄园门客的武艺与庄园主的临阵取舍。\n\n"
        "仁义之名须见诸行事，举荐之情也须以本领相承。此行需消耗一封「当阳义勇书」，请庄园主率众赴约，在五虎合阵之前展现庄园的担当。\n"
    ),
}
CURRENT_ITEM_COPY_OVERRIDES = {
    "baicaodan": "由常见百草炼制的入门疗伤丹药，可回复少量生命。",
    "book_shenyi_poxu": "自昆仑绝巅流传的紫金秘术，讲究文心神意与武道内劲相融，一眼看穿虚实，直破无形。",
    "book_thunder_control": "焦边卷角的雷法抄卷，虽名唤雷法，实则主要依靠武力与敏捷催动；据说当年抄录时，书房外头连劈了三道响雷。",
    "civil_skill_book_box": "从蛮族营帐里翻出的古旧书匣，里头藏着他们没看懂的武学抄卷。打开可随机得一本精妙文系或敏系秘术（含《红莲之舞》）。",
    "equip_zhuyuye": "重阳采下的青翠茱萸叶，清苦芬芳久散不去，挂在腰间既避瘟邪，又佑江湖一路平安。",
    "experience_fruit": "酸甜爽口的江湖奇果，仅限50级以下门客使用；嚼上一颗顿觉灵台清明，可缩短1小时门客升级时间。",
    "guest_rebirth_card": "江湖少有后悔药，但这一张算半颗！使用可令指定门客重归1级、重置成长方向，原学技能将清空（不可遗忘的专属自带技能将保留），所穿装备则退回仓库。",
    "guild_boss_relic_chest": "征讨帮会首领（黑风关等）所得的功勋铁匣，满是绿林豪客攒下的家底。开箱可得珍稀奇材，更有机会直接摸出传说橙装。",
    "guild_grain_boost_card": "“你的粮仓太满，我帮你分担点！”对可攻击目标使用，将双方现有粮食合起来平分（若己方存量高于对方则会反将差额分予对方，余数舍去，超出己方粮仓上限的部分会遗失；同一庄园1小时内至多中招1次）。",
    "guild_injury_card": "夜黑风高闷棍帖！对可攻击的目标庄园使用，令对方一名门客瞬间重伤、生命直跌至1（同一庄园1小时内至多中招1次）。",
    "guild_sheep_wrath": "别惹老实人，更别惹发飙的羊！消耗1根金条对可攻击目标使用，无视银库免掠保底，瞬间席卷清空对方当前庄园内的银两、粮食与驻庄护院（不含已出征、驻防及钱庄护院；同一庄园7天内至多中招1次）。",
    "guild_silver_boost_card": "江湖劫富济己经典款！对可攻击目标使用，将双方现有银两合起来平分（若己方存量高于对方则会反将差额分予对方，余数舍去，超出己方银库上限的部分会遗失；同一庄园1小时内至多中招1次）。",
    "guild_theft_card": "妙手空空的顺手牵羊帖！对可攻击的目标庄园使用，随机摸走仓库一件非绑定、可交易的蓝色及以上珍品（不含藏宝阁内物品与冻结中金条；同一庄园1小时内至多中招1次）。",
    "li_plum": "枝头刚摘的紫皮甘李，一口咬下清润回甘。每次使用可为全庄门客各回复5000点生命（全庄门客均满血时使用不会消耗）。",
    "march_order": "刻着飞马纹的急行军符，令箭一出全军脚底生风！24小时内所有个人出征（踢馆、侦察与个人进攻任务）耗时减少20%，重复使用将刷新时长。",
    "mid_autumn_mooncake": "广寒宫出炉的桂花大月饼，掰开不仅满口生香，馅里还藏着银粮伤药与各式江湖惊喜——运气好的话，连神兵秘术都能咬出来。",
    "millennium_zhuguo": "悬崖绝壁间千年方熟的赤红灵果，服下可将专属门客的四维成长倾向重归均衡，且完好保留现有稀有度与强化成果。",
    "mission_chest_v3_kunlun_fengtian_tan": "破开昆仑太古圣阵请出的至高仙匣，霞光隐现，气象万千。开启自有珍贵灵丹与古币，更有机会收获瑞兽神驹、镇世至宝与稀世秘术！",
    "mission_chest_v3_yaolu_hujing": "山间药庐以草绳捆扎的护经木盒，隐有药香。里头必藏易筋经卷，运气好还能顺带摸出灵丹异果或江湖秘术。",
    "mission_chest_v3_zhanlong_wuhu_shizhen": "五虎齐聚营前奉上的演武大礼！拆开有丰厚补给，更有机会收获珍稀名器、奇巧图纸，乃至赵云招募卷轴。",
    "mission_chest_v3_zhanlong_yanshan_shizi": "燕山雪道上并肩退匪后的谢礼，白袍小将顺手塞了些伤药锻材，箱底还可能藏着意想不到的好货。",
    "panfeng_guest_card": "“吾有上将潘凤，可斩华雄！”——至于斩没斩成，招进庄园亲自问他便知。使用后直接招募绿色门客「潘凤」（每座庄园限拥有1位）。",
    "peace_shield_large": "威严的鎏金大牌匾，挂上便能安心闭关种田！使用后获得72小时免战保护，期间双方互不可侦察或踢馆，但不影响野外资源点争夺。",
    "peace_shield_medium": "厚实的朱漆免战木牌，专治江湖恩怨没完没了。使用后获得24小时免战保护，期间双方互不可侦察或踢馆，但不影响野外资源点争夺。",
    "peace_shield_small": "往大门上一挂，“今夜打烊，谢绝踢馆！”使用后获得8小时免战保护，期间双方互不可侦察或踢馆，但不影响野外资源点争夺。",
    "sengoku_card_oda_nobunaga": "“天下布武”朱印犹新的霸主信物。集齐200张配「织田信长召唤卷轴」可召橙色门客「织田信长」，也可混凑200张战国人物卡并配「森兰丸召唤卷轴」召唤「森兰丸」。",
    "soul_container": "幽光流转的秘宝琉璃匣，可将一名30级以上空闲或归闲的可招募绿/蓝/紫门客炼化为不可交易饰品（属性随原门客而定：绿门客炼成蓝色「玉海棠」，蓝门客炼成紫色「北冥冰链」，紫门客炼成橙色「龙纹赤血佩」）。专属、非招募与全服唯一门客不可融合；融合后门客永久消失，原装备退回仓库。",
    "work_chest_small": "辛苦做工换来的小木箱，分量不大却沉甸甸的——拆开有工钱银两打底，还可能夹着边角料、兵器或几页秘术。",
    "xingdaorong_guest_card": "“说出吾名，吓汝一跳！”零陵上将气势这块就没输过。使用后直接招募绿色门客「邢道荣」（每座庄园限拥有1位）。",
    "xisuidan": "药香扑鼻的伐毛洗髓灵丹，仅限100级门客服用（普通门客至多10次），可重塑升级成长点数且总点数保底不低于当下水准；若已达成长上限，则保留总数并重分四维。",
}


def test_player_copy_snapshots_match_current_yaml():
    missions = {
        entry["key"]: entry for entry in yaml.safe_load((DATA / "mission_templates.yaml").read_text())["missions"]
    }
    items = {entry["key"]: entry for entry in load_item_templates_payload((DATA / "item_templates.yaml"))["items"]}
    assert len(rules.MISSION_UPDATES) == 27
    assert len(rules.ITEM_UPDATES) == 20
    for updates, current in ((rules.MISSION_UPDATES, missions), (rules.ITEM_UPDATES, items)):
        for key, fields in updates.items():
            assert set(fields) == {"description"}
            description = fields["description"]
            if key == "jingyanggang":
                # 后续迁移在旧文案后追加夜间出行提醒。
                description = description.rstrip() + "（注意别晚上出门哦）\n"
            elif current is missions and key in CURRENT_MISSION_COPY_OVERRIDES:
                description = CURRENT_MISSION_COPY_OVERRIDES[key]
            elif current is items and key in CURRENT_ITEM_COPY_OVERRIDES:
                description = CURRENT_ITEM_COPY_OVERRIDES[key]
            elif current is items and key in polish_376.ITEM_DESCRIPTION_UPDATES:
                description = polish_376.ITEM_DESCRIPTION_UPDATES[key][1]
            assert description == current[key]["description"]
            assert fields["description"].strip()

    # 核对玩家会据以决策的文案，与实际兵力、奖励数量及掉落概率相符。
    assert "两千四百" in missions["wagangzhai_nixi"]["description"]
    assert sum(missions["wagangzhai_nixi"]["enemy_troops"].values()) == 2400
    assert "分桃宝箱" in missions["taozi_fenban"]["description"]
    peach_rewards = items["mission_chest_v3_taozi_fenban"]["effect_payload"]["item_rewards"]
    peach = next(reward for reward in peach_rewards if reward["item_key"] == "experience_peach")
    assert peach["min_quantity"] == peach["max_quantity"] == 15
    assert "河西走廊" not in missions["shanhaiguan"]["description"]
    wuhu_chest = items["mission_chest_v3_zhanlong_wuhu_shizhen"]
    groups = {group["label"]: group for group in wuhu_chest["effect_payload"]["random_item_groups"]}
    assert "赵云招募卷轴" in wuhu_chest["description"]
    assert 0 < groups["zhaoyun_guest_scroll"]["chance"] <= 1
    assert groups["zhaoyun_guest_scroll"]["choices"] == [{"item_key": "zhaoyun_guest_scroll", "weight": 1}]
    assert 0 < groups["赵云名器"]["chance"] <= 1
    assert groups["赵云名器"]["choices"] == [
        {"item_key": "equip_shuduanbaijinpao", "weight": 2},
        {"item_key": "equip_longdanqiang", "weight": 2},
        {"item_key": "equip_chituma", "weight": 1},
    ]
    assert "图纸" in wuhu_chest["description"]
    assert groups["blueprint_top_orange"]["choices"]


@pytest.mark.django_db
def test_player_copy_migration_is_idempotent_and_preserves_rules_and_instances(manor_with_user):
    manor, _ = manor_with_user
    missions = []
    for index, key in enumerate(rules.MISSION_UPDATES):
        mission, _ = MissionTemplate.objects.update_or_create(
            key=key,
            defaults={
                "name": f"保留任务名称{index}",
                "description": "更新前的任务介绍",
                "difficulty": "intermediate",
                "enemy_guests": [{"key": "preserved_enemy", "label": "保留敌将", "skills": ["preserved_skill"]}],
                "enemy_troops": {"dao_sheng": index + 7},
                "enemy_troops_display": {"dao_sheng": index + 700},
                "enemy_technology": {"level": 6, "guest_level": 81, "levels": {"wolf_hp": 4}},
                "entry_cost": {"preserved_token": index + 1},
                "drop_table": {"preserved_reward": index + 9},
                "probability_drop_table": {"preserved_reward": {"chance": 0.3, "count": 2}},
                "daily_limit": 7,
                "mission_card_daily_limit": 2,
                "base_travel_time": 4321,
                "available_weekdays": [2, 4],
            },
        )
        missions.append(mission)
    item_templates = []
    for index, key in enumerate(rules.ITEM_UPDATES):
        template, _ = ItemTemplate.objects.update_or_create(
            key=key,
            defaults={
                "name": f"保留道具名称{index}",
                "description": "更新前的道具介绍",
                "effect_type": "tool",
                "effect_payload": {"action": "preserved_action", "required_items": {"preserved_token": index + 1}},
                "price": index + 321,
                "image": f"items/preserved_{index}.webp",
                "tradeable": True,
                "default_bound": True,
                "is_usable": False,
                "rarity": "purple",
                "storage_space": 47,
            },
        )
        item_templates.append(template)
        for location in InventoryItem.StorageLocation.values:
            InventoryItem.objects.update_or_create(
                manor=manor,
                template=template,
                storage_location=location,
                defaults={"quantity": 19, "bound_quantity": 8},
            )
    MissionTemplate.objects.create(
        key="copy_unrelated_mission", name="其他任务", description="保留其他介绍", drop_table={"silver": 12345}
    )
    unrelated_item = ItemTemplate.objects.create(
        key="copy_unrelated_item", name="其他道具", description="保留其他道具介绍", effect_payload={"hp": 987}
    )
    InventoryItem.objects.create(manor=manor, template=unrelated_item, quantity=23, bound_quantity=11)
    run = MissionRun.objects.create(
        manor=manor,
        mission=missions[0],
        guest_snapshots=[{"id": 123, "current_hp": 456}],
        troop_loadout={"dao_sheng": 67},
        travel_time=456,
    )
    before_missions = list(MissionTemplate.objects.order_by("id").values())
    before_items = list(ItemTemplate.objects.order_by("id").values())
    before_inventory = list(InventoryItem.objects.filter(manor=manor).order_by("id").values())
    before_run = MissionRun.objects.filter(pk=run.pk).values().get()
    expected_missions = deepcopy(before_missions)
    expected_items = deepcopy(before_items)
    for rows, updates in ((expected_missions, rules.MISSION_UPDATES), (expected_items, rules.ITEM_UPDATES)):
        for row in rows:
            if row["key"] in updates:
                row["description"] = updates[row["key"]]["description"]

    for _ in range(2):
        rules.sync_player_facing_copy(apps, SimpleNamespace(connection=connection))
        assert list(MissionTemplate.objects.order_by("id").values()) == expected_missions
        assert list(ItemTemplate.objects.order_by("id").values()) == expected_items
        assert list(InventoryItem.objects.filter(manor=manor).order_by("id").values()) == before_inventory
        assert MissionRun.objects.filter(pk=run.pk).values().get() == before_run


@pytest.mark.django_db
def test_copy_migration_updates_affixed_equipment_without_rebuilding_it(manor_with_user):
    manor, _ = manor_with_user
    equipment = ItemTemplate.objects.create(
        key="copy_affixed_pojunji",
        name="锋锐破军戟",
        description="旧的破军戟介绍",
        effect_type="equip_weapon",
        rarity="orange",
        image="items/preserved_affixed_pojunji.webp",
        price=91234,
        effect_payload={
            "equipment_base_key": "equip_pojunji",
            "affixes": [{"key": "sharp", "value": 37}],
            "force": 654,
            "agility": 98,
        },
    )
    other_equipment = ItemTemplate.objects.create(
        key="copy_other_affixed_weapon",
        name="其他词缀武器",
        description="保留其他基础武器的说明",
        effect_type="equip_weapon",
        effect_payload={"equipment_base_key": "equip_unrelated_base", "force": 678},
    )
    other_tool = ItemTemplate.objects.create(
        key="copy_tool_with_equipment_key",
        name="非装备道具",
        description="保留非装备道具说明",
        effect_type="tool",
        effect_payload={"equipment_base_key": "equip_pojunji", "action": "preserved_action"},
    )
    for template in (equipment, other_equipment, other_tool):
        InventoryItem.objects.create(manor=manor, template=template, quantity=5, bound_quantity=3)
    expected_equipment = ItemTemplate.objects.filter(pk=equipment.pk).values().get()
    expected_equipment["description"] = rules.ITEM_UPDATES["equip_pojunji"]["description"]
    before_other = list(ItemTemplate.objects.filter(pk__in=[other_equipment.pk, other_tool.pk]).order_by("id").values())
    before_inventory = list(InventoryItem.objects.filter(manor=manor).order_by("id").values())

    for _ in range(2):
        rules.sync_player_facing_copy(apps, SimpleNamespace(connection=connection))
        assert ItemTemplate.objects.filter(pk=equipment.pk).values().get() == expected_equipment
        assert (
            list(ItemTemplate.objects.filter(pk__in=[other_equipment.pk, other_tool.pk]).order_by("id").values())
            == before_other
        )
        assert list(InventoryItem.objects.filter(manor=manor).order_by("id").values()) == before_inventory


def test_polish_0376_snapshots_match_current_yaml_and_boxes_avoid_raw_drop_rates():
    items = {entry["key"]: entry for entry in load_item_templates_payload((DATA / "item_templates.yaml"))["items"]}
    assert polish_376.ITEM_DESCRIPTION_UPDATES
    for key, (prev_desc, new_desc) in polish_376.ITEM_DESCRIPTION_UPDATES.items():
        assert key in items, key
        assert prev_desc.strip() and new_desc.strip()
        assert prev_desc != new_desc
        expected_desc = CURRENT_ITEM_COPY_OVERRIDES.get(key, new_desc)
        assert expected_desc.strip(), key
        assert items[key]["description"] == expected_desc, key
        if key in polish_376.UPDATED_EQUIPMENT_KEYS:
            assert str(items[key]["effect_type"]).startswith("equip_"), key

    forbidden_box_tokens = ("%", "％", "非套装", "毕业", "维克里", "周常", "不含套装", "不再开出")
    for key, entry in items.items():
        if entry.get("effect_type") == "loot_box":
            desc = entry.get("description") or ""
            assert desc.strip(), key
            for token in forbidden_box_tokens:
                assert token not in desc, f"{key} description still contains {token!r}: {desc}"

    luanwu_shop = yaml.safe_load((DATA / "luanwu_shop.yaml").read_text(encoding="utf-8"))
    device_bp = next(row for row in luanwu_shop["items"] if row["key"] == "device_blueprint")
    assert "%" not in device_bp["description"]


@pytest.mark.django_db
def test_polish_0376_migration_updates_base_and_affixed_items_idempotently_and_reversibly(manor_with_user):
    manor, _ = manor_with_user
    box_key = "guild_gear_box_master"
    equip_key = "equip_fangtianhuaji"
    prev_box, new_box = polish_376.ITEM_DESCRIPTION_UPDATES[box_key]
    prev_equip, new_equip = polish_376.ITEM_DESCRIPTION_UPDATES[equip_key]

    box_tpl, _ = ItemTemplate.objects.update_or_create(
        key=box_key,
        defaults={
            "name": "帮会宗师秘匣",
            "description": prev_box,
            "effect_type": "loot_box",
            "rarity": "purple",
            "price": 12345,
            "effect_payload": {"gear_chance": 1, "gear_choices": [{"item_key": "equip_panlonggun", "weight": 1}]},
        },
    )
    equip_tpl, _ = ItemTemplate.objects.update_or_create(
        key=equip_key,
        defaults={
            "name": "方天画戟",
            "description": prev_equip,
            "effect_type": "equip_weapon",
            "rarity": "orange",
            "price": 54321,
            "effect_payload": {"required_level": 80, "force": 99},
        },
    )
    affixed_tpl = ItemTemplate.objects.create(
        key="affix_force__equip_fangtianhuaji_test",
        name="力量之方天画戟",
        description=prev_equip,
        effect_type="equip_weapon",
        rarity="orange",
        price=54321,
        effect_payload={"equipment_base_key": equip_key, "equipment_affix": "force", "force": 120},
    )
    unrelated_tool = ItemTemplate.objects.create(
        key="polish_0376_unrelated_tool",
        name="无关道具",
        description="原样保留",
        effect_type="tool",
        effect_payload={"equipment_base_key": equip_key, "action": "noop"},
    )
    for tpl in (box_tpl, equip_tpl, affixed_tpl, unrelated_tool):
        InventoryItem.objects.create(manor=manor, template=tpl, quantity=3, bound_quantity=1)

    before_inventory = list(InventoryItem.objects.filter(manor=manor).order_by("id").values())
    schema = SimpleNamespace(connection=connection)

    for _ in range(2):
        polish_376.apply_polished_item_descriptions(apps, schema)
        box_tpl.refresh_from_db()
        equip_tpl.refresh_from_db()
        affixed_tpl.refresh_from_db()
        unrelated_tool.refresh_from_db()
        assert box_tpl.description == new_box
        assert equip_tpl.description == new_equip
        assert affixed_tpl.description == new_equip
        assert unrelated_tool.description == "原样保留"
        assert affixed_tpl.effect_payload == {"equipment_base_key": equip_key, "equipment_affix": "force", "force": 120}
        assert list(InventoryItem.objects.filter(manor=manor).order_by("id").values()) == before_inventory

    polish_376.revert_polished_item_descriptions(apps, schema)
    box_tpl.refresh_from_db()
    equip_tpl.refresh_from_db()
    affixed_tpl.refresh_from_db()
    unrelated_tool.refresh_from_db()
    assert box_tpl.description == prev_box
    assert equip_tpl.description == prev_equip
    assert affixed_tpl.description == prev_equip
    assert unrelated_tool.description == "原样保留"
