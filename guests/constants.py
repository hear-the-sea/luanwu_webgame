"""
门客系统相关常量
"""

from common.constants.time import TimeConstants  # noqa: F401

RARITY_CONVERSION_TEMPLATE_KEY_PREFIX = "guest_rarity_conversion_"

# 每庄园同角色同一时间仅可持有一次；辞退、处决、被收编或过期释放后会重置持有标记，允许按原途径重新获取。
NING_KEY = "orig_ning_caichen"
XIAOQIAN_KEY = "orig_nie_xiaoqian"
YAN_KEY = "orig_yan_chixia"
QIANNV_GUEST_KEYS = frozenset({NING_KEY, XIAOQIAN_KEY, YAN_KEY})

# 阿拉丁神灯隐藏门客与专属被动
GENIE_TEMPLATE_KEY = "orig_aladdin_genie"
JINTONG_TEMPLATE_KEY = "orig_aladdin_jintong"
YUNV_TEMPLATE_KEY = "orig_aladdin_yunv"
ALADDIN_GUEST_KEYS = frozenset({GENIE_TEMPLATE_KEY, JINTONG_TEMPLATE_KEY, YUNV_TEMPLATE_KEY})
GENIE_THREE_WISHES_SKILL_KEY = "aladdin_genie_three_wishes"
JINTONG_WORK_SILVER_SKILL_KEY = "aladdin_jintong_work_silver"
YUNV_WORK_CHEST_SKILL_KEY = "aladdin_yunv_work_chest"

# 圣诞节「雪夜红袍客」专属门客与不可遗忘被动
SANTA_TEMPLATE_KEY = "orig_santa_claus"
RUDOLPH_TEMPLATE_KEY = "orig_rudolph"
SANTA_OVERLOADED_DELIVERY_SKILL_KEY = "santa_overloaded_delivery"
RUDOLPH_SLEIGH_EXPRESS_SKILL_KEY = "rudolph_sleigh_express"
RUDOLPH_TRAVEL_TIME_MULTIPLIER = 0.85

# 蜡笔小新专属不可遗忘主动技能
CRAYON_SHINCHAN_TEMPLATE_KEY = "orig_crayon_shinchan_purple"
SHINCHAN_BUTT_HULA_SKILL_KEY = "shinchan_butt_hula"

# 爱德华专属不可遗忘被动技能（单次承伤硬封顶：蓝 45% / 紫 40%）
EDWARD_BLUE_TEMPLATE_KEY = "orig_edward_blue"
EDWARD_PURPLE_TEMPLATE_KEY = "orig_edward_purple"
EDWARD_ARMOR_BLUE_SKILL_KEY = "edward_tempered_alchemy_armor_blue"
EDWARD_ARMOR_PURPLE_SKILL_KEY = "edward_tempered_alchemy_armor_purple"
EDWARD_ARMOR_BLUE_CAP_RATIO = 0.45
EDWARD_ARMOR_PURPLE_CAP_RATIO = 0.40

# 这些升阶模板代表同一名门客；招募和收编时应按人物判重。
UPGRADE_TEMPLATE_FAMILIES = (
    ("hist_sljnbc_0589", "hist_sljnbc_0589_blue", "hist_sljnbc_0589_purple"),
    ("hist_sljnbc_0590", "hist_sljnbc_0590_blue", "hist_sljnbc_0590_purple"),
)

# 超级门客易容卡的效果配置。头像覆盖只允许使用受控的逻辑 key，避免把任意文件路径写入门客数据。
SUPER_GUEST_DISGUISE_ACTION = "disguise_guest"
SUPER_GUEST_DISGUISE_AVATAR_KEY = "lvbu_monkey"
SUPER_GUEST_DISGUISE_AVATAR_PATH = "guests/lvbu_monkey.webp"
SUPER_GUEST_DISGUISE_HP_BONUS = 800
SUPER_GUEST_DISGUISE_FORCE_BONUS = 20
SUPER_GUEST_DISGUISE_AGILITY_BONUS = 20

# 超级门客召唤卡只从可通过招募获得的未拥有橙色门客中随机选择。
SUPER_GUEST_SUMMON_ACTION = "summon_unobtained_orange_guest"

# 普通门客易容卡只允许使用素材目录中这三类头像，服务端会再次校验文件名，
# 不把客户端提交的路径直接交给存储层。
GUEST_DISGUISE_AVATAR_ACTION = "disguise_guest_avatar"
GUEST_DISGUISE_AVATAR_PREFIXES = ("monkey", "pig", "duck")
