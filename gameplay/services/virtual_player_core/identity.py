"""Player-like manor name generation for virtual players.

Generates natural Chinese web strategy / historical manor player names across
five calibrated styles (everyday, latin, modern, nickname, classical) with:
- Oversupplied hand-curated organic pools (~1,400+ distinct entries) spanning
  varied lengths (2-8 chars), irregular conversational phrasing, regional/scenic
  manor names, Spring-Autumn historical idioms, wuxia/poetic handles, fishing/
  slacker/life humor, everyday Chinese names, and clean English/pinyin handles
- Strict per-theme and per-franchise quotas (preventing fruit-market, pet-shop,
  textbook-history, anime-squad, wordplay-surname, or 2+2 matrix saturation)
- Zero bilingual Chinese/English twin collisions
- Low digit density (~4-6%) using realistic birth-years, MMDD birthdays, and
  meaningful short numbers only (never random meaningless 3-digit tails)
- Prestige-band realism (SLG combat-oriented Top-35 distribution)
- Stem-level deduplication (including scenic single-char estate suffixes)
"""

from __future__ import annotations

import random
import re
from collections.abc import Callable, Iterable, Mapping

HIGH_PRESTIGE_BANDS = frozenset({"senior", "veteran", "elite", "legend", "mythic"})
LOW_PRESTIGE_BANDS = frozenset({"newbie", "junior"})

# 高频单姓（仅用于自然称呼与姓氏山庄，避免拼出「老西 / 老鑫 / 老晨」）
_COMMON_SURNAMES = (
    "王",
    "李",
    "张",
    "刘",
    "陈",
    "杨",
    "赵",
    "黄",
    "周",
    "吴",
    "徐",
    "孙",
    "胡",
    "朱",
    "高",
    "林",
    "何",
    "郭",
    "马",
    "罗",
    "梁",
    "宋",
    "郑",
    "谢",
    "韩",
    "唐",
    "冯",
    "于",
    "董",
    "程",
    "曹",
    "袁",
    "邓",
    "许",
    "沈",
    "曾",
    "彭",
    "吕",
    "苏",
    "卢",
    "蒋",
    "蔡",
    "丁",
    "魏",
    "叶",
    "田",
    "潘",
    "杜",
    "方",
    "余",
    "顾",
    "秦",
    "陆",
    "孟",
    "贺",
    "薛",
    "范",
    "石",
    "崔",
    "谭",
)

# 仅用于「阿X」的自然名用字
_A_PREFIX_CHARS = (
    "杰",
    "明",
    "强",
    "飞",
    "伟",
    "磊",
    "超",
    "涛",
    "勇",
    "辉",
    "刚",
    "波",
    "斌",
    "鹏",
    "凯",
    "浩",
    "峰",
    "龙",
    "虎",
    "豪",
    "哲",
    "宁",
    "博",
    "洋",
    "宇",
    "成",
    "东",
    "南",
    "乐",
    "宝",
    "七",
    "九",
    "顺",
    "良",
    "俊",
    "远",
    "泽",
    "坤",
    "瑞",
    "康",
    "华",
    "海",
    "林",
    "森",
    "松",
    "川",
    "航",
    "铭",
    "福",
    "财",
    "旺",
)

# 仅用于「大X」的自然口语字（杜绝「大阳」「大宁」类怪词）
_DA_PREFIX_CHARS = (
    "飞",
    "海",
    "头",
    "壮",
    "鹏",
    "伟",
    "勇",
    "强",
    "龙",
    "虎",
    "军",
    "明",
    "涛",
    "磊",
    "刚",
    "辉",
    "超",
    "杰",
    "宝",
    "白",
    "黑",
    "胖",
    "熊",
    "猫",
    "鱼",
    "虾",
    "树",
    "山",
    "河",
    "风",
    "雷",
    "圣",
    "侠",
    "锤",
    "碗",
    "牛",
)

# 仅用于「小X」的自然昵称字
_XIAO_PREFIX_CHARS = (
    "胖",
    "飞",
    "白",
    "黑",
    "明",
    "杰",
    "宇",
    "凯",
    "浩",
    "磊",
    "涛",
    "辉",
    "龙",
    "虎",
    "鹏",
    "鱼",
    "猫",
    "熊",
    "鹿",
    "马",
    "羊",
    "兔",
    "舟",
    "雨",
    "风",
    "雪",
    "月",
    "星",
    "满",
    "七",
    "九",
    "宝",
    "米",
    "麦",
    "豆",
    "果",
    "糖",
    "桃",
    "橘",
    "柚",
    "竹",
    "松",
    "枫",
    "溪",
    "川",
    "安",
    "宁",
    "乐",
    "晴",
    "夏",
    "秋",
    "冬",
    "北",
    "南",
    "西",
    "东",
)

# 日常男性/中性真实人名与接地气绰号（契合历史策略页游主力受众画像）
_EVERYDAY_CORE_NAMES = (
    "石头",
    "铁柱",
    "虎子",
    "胖虎",
    "二胖",
    "二狗子",
    "铁牛",
    "二牛",
    "栓柱",
    "旺财",
    "来福",
    "富贵",
    "顺子",
    "胖墩",
    "瘦猴",
    "眼镜",
    "强子",
    "亮子",
    "涛子",
    "斌子",
    "杰子",
    "浩子",
    "辉子",
    "刚子",
    "磊子",
    "军子",
    "峰子",
    "超子",
    "阳子",
    "建军",
    "建国",
    "国庆",
    "卫国",
    "志强",
    "浩然",
    "子豪",
    "俊杰",
    "明远",
    "文博",
    "宇航",
    "佳明",
    "一帆",
    "志远",
    "鹏飞",
    "晓明",
    "思远",
    "嘉豪",
    "晓峰",
    "海涛",
    "振华",
    "明辉",
    "宏伟",
    "国强",
    "永强",
    "晓东",
    "伟杰",
    "文杰",
    "志明",
    "家豪",
    "宇轩",
    "泽宇",
    "春生",
    "秋实",
    "冬阳",
    "夏木",
    "东升",
    "北岸",
    "西溪",
    "洛城",
    "周游",
    "陆离",
    "许愿",
    "江畔",
    "苏合",
    "程风",
    "宋辞",
    "沈舟",
    "顾南",
    "天明",
    "子健",
    "博洋",
    "俊宇",
    "景浩",
    "逸飞",
    "博文",
    "子轩",
    "泽楷",
    "昊天",
    "启航",
    "晨光",
    "正阳",
    "鸿飞",
    "云飞",
    "志华",
    "德明",
    "永康",
    "成龙",
    "长河",
    "山河",
    "远航",
    "江涛",
    "军哥",
    "飞哥",
    "鹏哥",
    "峰哥",
    "明哥",
    "华哥",
    "勇哥",
    "凯哥",
    "超哥",
    "龙哥",
    "虎哥",
    "豪哥",
    "威哥",
)

# 真实女性常见名/叠字昵称（适度比例，不在高声望榜刷屏）
_EVERYDAY_FEMALE_NAMES = (
    "佳宁",
    "思琪",
    "雨桐",
    "紫涵",
    "诗涵",
    "依诺",
    "可心",
    "心怡",
    "书瑶",
    "安然",
    "欣怡",
    "若溪",
    "语桐",
    "梦瑶",
    "佳琪",
    "晓敏",
    "晨曦",
    "沐阳",
    "瑞雪",
    "婷婷",
    "雯雯",
    "丹丹",
    "静静",
    "娜娜",
    "琳琳",
    "悦悦",
    "天天",
    "乐乐",
    "豆豆",
    "果果",
    "毛毛",
)

# 水果/零食/可爱吃食小名（受 theme:fruit_food 严格限额，绝不变成水果摊）
_EVERYDAY_FOOD_FRUIT_NAMES = (
    "团子",
    "丸子",
    "包子",
    "汤圆",
    "年糕",
    "麻薯",
    "布丁",
    "糯米",
    "红豆",
    "奶糖",
    "曲奇",
    "薯片",
    "蛋挞",
    "泡芙",
    "柚子",
    "芒果",
    "桃子",
    "橙子",
    "板栗",
    "花生",
    "核桃",
    "土豆",
    "芝麻",
    "草莓",
    "蓝莓",
    "樱桃",
    "葡萄",
    "西瓜",
    "荔枝",
    "菠萝",
    "车厘子",
)

# 拆字姓（受 theme:wordplay <= 3 限额，绝不一口气出现七八个）
_WORDPLAY_SURNAME_TUPLE = (
    "木子李",
    "口天吴",
    "耳东陈",
    "弓长张",
    "言午许",
    "双木林",
    "古月胡",
    "立早章",
    "草头黄",
    "三横王",
    "双人徐",
    "十八子李",
)

_EVERYDAY_NAMES = _EVERYDAY_CORE_NAMES + _EVERYDAY_FEMALE_NAMES + _EVERYDAY_FOOD_FRUIT_NAMES + _WORDPLAY_SURNAME_TUPLE

# 适合拼「X的庄园」的自然人称（剔除水果蔬菜及生硬词，绝不生成「玉米的庄园」「宏伟的庄园」）
_NATURAL_DE_MANOR_OWNERS = (
    "胖虎",
    "铁柱",
    "虎子",
    "石头",
    "二胖",
    "团子",
    "丸子",
    "浩然",
    "思远",
    "明远",
    "晓峰",
    "宇轩",
    "文博",
    "佳宁",
    "思琪",
    "雨桐",
    "若溪",
    "安然",
    "婷婷",
    "乐乐",
    "豆豆",
    "天天",
    "书瑶",
)

# 适合挂自然出生年份/吉利短数字的接地气中文昵称（绝不给「谢安」「宋词」「李牧」挂数字）
_EVERYDAY_DIGIT_OK_BASES = (
    "胖虎",
    "铁柱",
    "石头",
    "虎子",
    "二胖",
    "顺子",
    "强子",
    "亮子",
    "涛子",
    "团子",
    "丸子",
    "浩然",
    "志强",
    "晓峰",
    "海涛",
    "晓东",
    "飞哥",
    "鹏哥",
    "龙哥",
    "军哥",
)

_SURNAME_HONORIFICS = (
    "哥",
    "姐",
    "叔",
    "少",
    "总",
    "老板",
    "大叔",
    "掌柜",
)

_WORDPLAY_SURNAMES = frozenset(_WORDPLAY_SURNAME_TUPLE)

# 精选少量真实中英混排网名（彻底取消动态 Mr+姓 刷屏）
_MIXED_ZH_LATIN = (
    "阿Ken",
    "老K",
    "小V",
    "K神",
    "A哥",
    "C总",
    "小鱼er",
    "阿杰v5",
    "小Q",
    "大D",
    "七七K",
    "阿May",
    "小Joy",
    "CC小院",
    "老A",
    "阿Leo",
    "小Max",
    "大Ben",
    "阿Sam",
    "小Ray",
    "小北K",
    "Mr陈",
    "Mr林",
    "V哥",
    "J总",
)

# 常见真实人名英文（唯一可用于「X的庄园」和「X_中文姓」的人名池，杜绝 cipher的庄园）
_HUMAN_FIRST_NAMES = (
    "Alex",
    "Kevin",
    "Leo",
    "Eric",
    "Sam",
    "Tony",
    "Jason",
    "Frank",
    "Max",
    "David",
    "Peter",
    "Chris",
    "Ryan",
    "Lucas",
    "Alan",
    "Ben",
    "Jack",
    "Tom",
    "Carl",
    "Felix",
    "Henry",
    "Ivan",
    "Jay",
    "Kyle",
    "Luke",
    "Mark",
    "Nick",
    "Owen",
    "Paul",
    "Ray",
    "Sean",
    "Tim",
    "Victor",
    "Will",
    "Zack",
    "Andy",
    "Evan",
    "Gary",
    "Hugo",
    "Leon",
    "Mike",
    "Noah",
    "Oscar",
    "Simon",
    "Lily",
    "Lucy",
    "Amy",
    "Anna",
    "Luna",
    "Mia",
    "Nina",
    "Ruby",
    "Sara",
    "Tina",
    "Vivi",
    "Zoe",
    "Coco",
    "Kiki",
    "Momo",
)

# 真实中文玩家会用的英文/电竞/体育/咖啡词（已剔除与中文动漫/萌宠词库双语撞车的 Luffy/Naruto/Itachi/Corgi 等）
_LATIN_GAME_HANDLES = (
    "Echo",
    "Nova",
    "Zero",
    "Neo",
    "Kai",
    "Ken",
    "Kylin",
    "Shadow",
    "Spark",
    "Ace",
    "Frost",
    "Blaze",
    "Storm",
    "Atlas",
    "Ares",
    "Odin",
    "Loki",
    "Dante",
    "Nero",
    "Cloud",
    "Sora",
    "Riven",
    "Yuki",
    "Kira",
    "Haru",
    "Mika",
    "Kuro",
    "Shiro",
    "Sky",
    "Wind",
    "Star",
    "Wolf",
    "Fox",
    "Aurora",
    "Horizon",
    "Mirage",
    "Zenith",
    "Phoenix",
    "Falcon",
    "Avalon",
    "Oasis",
    "Haven",
    "Ronin",
    "Moonlight",
    "Starfall",
    "Skyline",
    "Arcadia",
    "Maple",
    "Willow",
    "Amber",
    "Orion",
    "Sirius",
    "Freya",
    "Mocha",
    "Latte",
    "Mochi",
    "Matcha",
    "Panda",
    "Sakura",
    "Tifa",
    "Link",
    "Zelda",
    "Kirito",
    "Asuna",
    "Saber",
    "Archer",
    "Levi",
    "Mikasa",
    "Joker",
    "Stark",
    "Thor",
    "Messi",
    "Kobe",
    "Curry",
    "Faker",
    "Uzi",
    "TheShy",
    "Doinb",
    "Clearlove",
    "Viper",
    "Scout",
    "Rookie",
)

_LATIN_HANDLES = _HUMAN_FIRST_NAMES + _LATIN_GAME_HANDLES
_HUMAN_FIRST_NAME_LOWER_SET = frozenset(name.lower() for name in _HUMAN_FIRST_NAMES)

# 仅用于「英文名_中文姓」自然拼接（如 Alex_chen / Leo_lin / Kevin_wu）
_COMMON_PINYIN_SURNAMES = (
    "chen",
    "wang",
    "li",
    "zhang",
    "liu",
    "yang",
    "zhao",
    "huang",
    "zhou",
    "wu",
    "xu",
    "sun",
    "lin",
    "hu",
    "gao",
    "guo",
    "he",
    "ma",
    "luo",
    "song",
    "tang",
    "ye",
    "yu",
    "lu",
    "shen",
    "han",
)

# 真实人名拼音 / 叠音 / 独立地名拼音（已全面清除与中文词库双语撞车的拼音词）
_PINYIN_HANDLES = (
    "chenhao",
    "chenyu",
    "wangwei",
    "liuyang",
    "zhanghao",
    "zhangwei",
    "liwei",
    "wangqiang",
    "chenlei",
    "liubo",
    "yangfan",
    "zhaolei",
    "zhaofei",
    "huangtao",
    "zhoubin",
    "zhoujie",
    "zhouyu",
    "wulei",
    "xubin",
    "xuhang",
    "xuwei",
    "sunlei",
    "sunwei",
    "sunhao",
    "linfeng",
    "linyu",
    "linhao",
    "gaobo",
    "gaofeng",
    "majun",
    "mawei",
    "huyang",
    "huwei",
    "zhengkai",
    "zhengwei",
    "xiepeng",
    "tangyu",
    "tanghao",
    "shenyi",
    "shenhao",
    "songtao",
    "songyu",
    "luohao",
    "hanlei",
    "hanxu",
    "caofei",
    "caowei",
    "dengyu",
    "pengbo",
    "guowei",
    "guohao",
    "hejun",
    "hewei",
    "luobin",
    "songkai",
    "tangbin",
    "yejun",
    "liangtao",
    "liangwei",
    "chengwei",
    "chenghao",
    "duyu",
    "tianhao",
    "tianwei",
    "fanjie",
    "luwei",
    "dinghao",
    "dingwei",
    "pankai",
    "panwei",
    "yulei",
    "xuyan",
    "chenxi",
    "gucheng",
    "laowang",
    "laoli",
    "laozhang",
    "laozhou",
    "laochen",
    "laoliu",
    "laoyang",
    "xiaoming",
    "xiaoli",
    "xiaochen",
    "xiaolin",
    "xiaowang",
    "xiaofei",
    "xiaobai",
    "xiaoyu",
    "dafei",
    "dahai",
    "dazhuang",
    "ahao",
    "ajie",
    "aqiang",
    "azhe",
    "aming",
    "afei",
    "along",
    "kaka",
    "bobo",
    "yoyo",
    "dudu",
    "nini",
    "pipi",
    "tutu",
    "xixi",
    "lala",
    "changan",
    "gusu",
    "luoyang",
    "linxi",
    "qingshan",
    "qingshi",
    "qinghe",
    "yanyu",
    "fusu",
    "canglan",
    "xingchen",
    "dongxue",
    "manman",
)

# 按真实中文姓氏人口权重排布首字母
_PINYIN_SURNAME_INITIALS = (
    "w",
    "w",
    "w",
    "l",
    "l",
    "l",
    "z",
    "z",
    "z",
    "c",
    "c",
    "c",
    "y",
    "y",
    "h",
    "h",
    "x",
    "x",
    "s",
    "s",
    "g",
    "g",
    "m",
    "m",
    "d",
    "f",
    "t",
    "j",
    "p",
    "q",
    "k",
    "b",
)
_PINYIN_GIVEN_INITIALS = (
    "j",
    "j",
    "h",
    "h",
    "y",
    "y",
    "z",
    "z",
    "m",
    "m",
    "x",
    "x",
    "w",
    "w",
    "l",
    "l",
    "c",
    "f",
    "t",
    "s",
    "k",
    "b",
    "q",
)
_FORBIDDEN_INITIAL_SUBSTRINGS = (
    "gm",
    "sb",
    "jb",
    "cnm",
    "nmsl",
    "cao",
    "fk",
    "fuck",
    "sex",
    "av",
    "cxk",
    "wc",
    "sm",
    "md",
    "ml",
    "nt",
    "rpm",
    "srb",
    "drq",
    "nwq",
)

_KEYBOARD_PREFIXES = ("qwe", "asd", "zxc", "abc")

# 接地气/佛系/钓鱼/经营/生活自嘲/不规则真人页游网名（核心主池，长度 2-7 字不规则变化）
_MODERN_SLG_LIFE = (
    "佛系种田",
    "佛系养老",
    "佛系收菜",
    "和平发展",
    "顺手收菜",
    "种地小能手",
    "专业种田",
    "屯粮专业户",
    "屯田小能手",
    "粮草先行",
    "高筑墙广积粮",
    "闷声发大财",
    "和气生财",
    "以和为贵",
    "邻里和睦",
    "下班玩会儿",
    "下班摸鱼",
    "摸鱼达人",
    "摸鱼专业户",
    "带薪摸鱼",
    "准点下班",
    "周末不上班",
    "再玩五分钟",
    "打完这把就睡",
    "上线签个到",
    "收菜专业户",
    "慢慢来",
    "平常心",
    "开心就好",
    "重在参与",
    "老实人",
    "单机玩家",
    "怀旧老玩家",
    "怀旧服老哥",
    "十年老兵",
    "乱舞老粉",
    "只想安静种田",
    "每天收个菜",
    "不爱早起",
    "早起困难户",
    "今天也很困",
    "睡到自然醒",
    "早睡早起",
    "不想上班",
    "不想加班",
    "回家种地",
    "退休生活",
    "提前退休",
    "财务自由",
    "顺风顺水",
    "恭喜发财",
    "招财进宝",
    "日进斗金",
    "暴富计划",
    "努力暴富",
    "攒钱买地",
    "小酌一杯",
    "午后阳光",
    "好好生活",
    "风紧扯呼",
    "先苟住",
    "稳如老狗",
    "吃瓜群众",
    "路过看看",
    "来看热闹",
    "到此一游",
    "月卡党",
    "零氪微肝",
    "欧气满满",
    "咸鱼翻身",
    "好运来",
    "热心市民",
    "周末愉快",
    "野生玩家",
    "挂机收菜",
    "安静发育",
    "不卷了",
    "躺平种地",
    "早八人",
    "喝茶看戏",
    "搬砖养家",
    "今天手气好",
    "熬夜冠军",
    "在路上",
    "走走停停",
    "去大理",
    "海边吹风",
    "看风景的人",
    "保安队长",
    "包租公",
    "隔壁老王",
    "村口二大爷",
    "全村的希望",
    "专业打酱油",
    "骑猪看夕阳",
    "干饭第一名",
    "今天吃什么",
    "深夜放毒",
    "脆皮打工人",
    "精神股东",
    "养老院院长",
    # 真实玩家高辨识度生活/策略/自嘲/钓鱼/饮食短句
    "喝茶看报",
    "遛弯大爷",
    "钓鱼佬",
    "永不空军",
    "空军总司令",
    "野钓达人",
    "种瓜得瓜",
    "种豆得豆",
    "自给自足",
    "丰衣足食",
    "安居乐业",
    "风调雨顺",
    "紫气东来",
    "鸿运当头",
    "财源滚滚",
    "金玉满堂",
    "家和万事兴",
    "打不过就加入",
    "能动手别吵吵",
    "以德服人",
    "人狠话不多",
    "低调做人",
    "挂机勿扰",
    "正在搬砖",
    "江湖救急",
    "借点粮草",
    "地主家没余粮",
    "家里有矿",
    "家里没矿",
    "承包鱼塘",
    "生产队长",
    "大地主",
    "小地主",
    "土财主",
    "庄稼汉",
    "老农",
    "种田老汉",
    "山野村夫",
    "一介布衣",
    "江湖散人",
    "无名氏",
    "张三李四",
    "甲乙丙丁",
    "屯屯鼠",
    "仓鼠党",
    "风景党",
    "剧情党",
    "收集控",
    "欧皇附体",
    "保底战神",
    "熬夜修仙",
    "夜猫子",
    "肝不动了",
    "养老玩家",
    "休闲玩家",
    "周一综合症",
    "周五快乐",
    "等放假",
    "盼周末",
    "隔壁村老张",
    "村东头老李",
    "村口小卖部",
    "老槐树下",
    "胡同口",
    "中年大叔",
    "资深宅男",
    "程序猿",
    "码农小张",
    "路边摊老板",
    "烧烤摊主",
    "半斤二锅头",
    "二两小面",
    "葱油拌面",
    "烤串配啤酒",
    "蛋炒饭不要葱",
    "微辣就行",
    "冰美式",
    "生椰拿铁",
    "三分甜",
    "半糖去冰",
    "不吃香菜",
    "奶茶去冰",
    "可乐加冰",
    "肥宅快乐水",
    "西瓜最中间",
    "烤冷面加蛋",
    "铁锅炖大鹅",
    "猪脚饭",
)

# 起名困难户（受 theme:naming_fatigue <= 7 限额）
_MODERN_NAMING_FATIGUE = (
    "随便起个名",
    "起名好难",
    "不知道叫啥",
    "想不出名字",
    "取名困难症",
    "起名废",
    "还没想好",
    "就叫这个吧",
    "叫什么好呢",
    "真难起名",
    "无名小卒",
    "先叫这个",
)

# 萌宠动物（受 theme:pet <= 12 限额，绝不变成宠物图鉴）
_MODERN_PETS = (
    "大橘为重",
    "卡皮巴拉",
    "折耳猫",
    "三花猫",
    "狸花猫",
    "奶牛猫",
    "布偶猫",
    "胖橘",
    "橘座",
    "招财猫",
    "二哈",
    "柯基",
    "柴犬",
    "金毛",
    "萨摩耶",
    "边牧",
    "小熊猫",
    "企鹅",
    "海獭",
    "龙猫",
)

# 80/90 后动漫/游戏情怀（按作品分桶限额 + 总量限额，绝不五人小队齐刷刷出场）
_MODERN_ANIME_GAME = (
    "樱木花道",
    "流川枫",
    "三井寿",
    "仙道彰",
    "索隆",
    "路飞",
    "香克斯",
    "卡卡西",
    "宇智波鼬",
    "自来也",
    "八神庵",
    "草薙京",
    "不知火舞",
    "杀生丸",
    "犬夜叉",
    "怪盗基德",
    "坂田银时",
    "喷火龙",
    "耿鬼",
    "可达鸭",
    "卡比兽",
    "贝吉塔",
    "德玛西亚",
    "盖伦",
    "亚索",
    "盲僧",
    "提莫",
    "泉水指挥官",
    "落地成盒",
    "峡谷先锋",
    "野区霸主",
    "红警指挥官",
    "魔兽老兵",
    "暗黑老玩家",
    "传奇老骨灰",
    "梦幻老玩家",
    "李逍遥",
    "赵灵儿",
    "重楼",
    "景天",
)

_MODERN_GENERAL = _MODERN_SLG_LIFE + _MODERN_NAMING_FATIGUE + _MODERN_PETS + _MODERN_ANIME_GAME

# 仅 newbie / junior 段位可见的萌新口语（高段位绝不出现）
_MODERN_LOW_BAND_ONLY = (
    "别打我我是萌新",
    "萌新求带",
    "菜鸟一只",
    "新手上路",
    "刚入坑",
    "路人甲",
    "炮灰乙",
    "酱油党",
    "打我掉装备",
    "手下留情",
    "友好邻居",
    "白嫖怪",
    "非酋本酋",
    "打不过就跑",
    "躺平任嘲",
    "退堂鼓选手",
    "先发育",
    "别抢我粮",
    "弱弱路过",
)

_MODERN_SHORT_NUM_OK = frozenset({"老实人", "包租公", "胖橘", "二哈", "柯基", "柴犬", "月卡党", "钓鱼佬"})

# 春秋战国 / 历史人物（受 theme:history_person <= 18 及战国四公子 <= 1 限额，绝不历史课本点名）
_HISTORY_PERSONS = (
    "信陵君",
    "春申君",
    "孟尝君",
    "平原君",
    "鬼谷子",
    "范蠡",
    "张良",
    "韩信",
    "白起",
    "王翦",
    "李牧",
    "廉颇",
    "吴起",
    "孙武",
    "管仲",
    "伍子胥",
    "荆轲",
    "庄周",
    "墨子",
    "蒙恬",
    "项羽",
    "霍去病",
    "卫青",
    "李广",
    "赵子龙",
    "周公瑾",
    "诸葛亮",
    "司马懿",
    "郭嘉",
    "关云长",
    "辛弃疾",
    "苏东坡",
    "李太白",
    "王阳明",
    "戚继光",
    "岳鹏举",
    "唐伯虎",
    "王羲之",
    "陶渊明",
)

# 春秋 / 策略 / 诗词豪情短语（不规则 2-6 字，高段位 SLG 玩家最真实自选风格）
_HISTORY_IDIOMS_CHUNQIU = (
    "秦时明月",
    "春秋一梦",
    "春秋大梦",
    "逐鹿中原",
    "问鼎中原",
    "封狼居胥",
    "合纵连横",
    "卧薪尝胆",
    "暗度陈仓",
    "破釜沉舟",
    "金戈铁马",
    "铁马冰河",
    "燕赵悲歌",
    "易水寒",
    "风萧萧",
    "墨家巨子",
    "大秦锐士",
    "乱世枭雄",
    "秦风",
    "汉风",
    "楚辞",
    "十年磨一剑",
    "百步穿杨",
    "千军万马",
    "万夫莫开",
    "单刀赴会",
    "草船借箭",
    "火烧赤壁",
    "三顾茅庐",
    "桃园三结义",
    "一壶老酒",
    "两袖清风",
    "五湖四海",
    "十面埋伏",
    "对酒当歌",
    "何以解忧",
    "唯有杜康",
    "把酒问青天",
    "独钓寒江雪",
    "江枫渔火",
    "醉卧美人膝",
    "醒掌天下权",
    "布衣卿相",
    "草莽英雄",
    "一个人的江湖",
    "一世长安",
    "半生缘",
    "马踏飞燕",
    "背水一战",
    "四面楚歌",
)

# 独立花木名（单独受 theme:flower_plant <= 10 限额，不在 SLG 榜单扎堆开花卉市场）
_FLORA_PLANT_NAMES = (
    "梧桐",
    "银杏",
    "向日葵",
    "蒲公英",
    "薄荷",
    "茉莉",
    "栀子",
    "青柠",
    "白桃",
    "海棠",
    "丁香",
    "紫藤",
    "木棉",
)

# 2-6 字真实清雅 / 心境 / 诗词网名（长度错落、无百科表味）
_POETIC_STANDALONE = (
    "南风",
    "晚风",
    "清茶",
    "听雨",
    "浮生",
    "微澜",
    "半夏",
    "初见",
    "拾光",
    "浅笑",
    "归鸿",
    "星河",
    "山海",
    "落雪",
    "知秋",
    "流年",
    "青禾",
    "白露",
    "惊蛰",
    "谷雨",
    "芒种",
    "寒露",
    "霜降",
    "立秋",
    "松烟",
    "竹影",
    "墨染",
    "云舒",
    "风禾",
    "北辰",
    "南乔",
    "苏木",
    "陈皮",
    "知意",
    "微醺",
    "暮色",
    "初雪",
    "晚霞",
    "晨露",
    "清泉",
    "风铃",
    "纸鸢",
    "竹蜻蜓",
    "萤火虫",
    "长安客",
    "风满楼",
    "醉清风",
    "听雪楼",
    "一叶舟",
    "看云去",
    "旧时光",
    "风起时",
    "折柳人",
    "青衣客",
    "温酒客",
    "孤舟翁",
    "山中人",
    "半日闲",
    "烟火气",
    "白日梦",
    "林深",
    "江北",
    "江南",
    "陆沉",
    "周牧",
    "沈清",
    "顾北",
    "许安",
    "程远",
    "苏白",
    "季风",
    "谢安",
    "温良",
    "孟夏",
    "梁川",
    "宋词",
    "唐宁",
    "秦川",
    "韩彻",
    "陈默",
    "徐行",
    "江离",
    "方舟",
    "夏至",
    "冬青",
    "木木",
    "七七",
    "九九",
    "念念",
    "安安",
    "北冥",
    "南柯",
    "清欢",
    "初夏",
    "听雪",
    "看海",
    "吹风",
    "青衣",
    "长夜",
    "归人",
    "林夕",
    "晚安",
    "旧梦",
    "秋风辞",
    "长安月",
    "半生瓜",
    "故人归",
    "云深处",
    "听风者",
    "观云客",
    "煮茶人",
    "远行客",
    "霜叶红",
    "南风知意",
    "清风徐来",
    "云淡风轻",
    "半盏清茶",
    "听风看海",
    "山海皆平",
    "奔赴山海",
    "风吹麦浪",
    "风吹麦田",
    "风吹半夏",
    "风吹过夏天",
    "追风少年",
    "十里春风",
    "白茶清欢",
    "星河入梦",
    "岁岁平安",
    "静水流深",
    "长风破浪",
    "一蓑烟雨",
    "心向暖阳",
    "岁月静好",
    "落日余晖",
    "且听风吟",
    "轻舟已过",
    "明月清风",
    "浮生若梦",
    "青梅煮酒",
    "闲庭信步",
    "风禾尽起",
    "见山是山",
    "春和景明",
    "水木清华",
    "顺其自然",
    "知足常乐",
    "随遇而安",
    "平安喜乐",
    "人间烟火",
    "人间值得",
    "自在如风",
    "往事随风",
    "海阔天空",
    "笑看风云",
    "淡看流年",
    "天朗气清",
    "行云流水",
    "不负韶华",
    "山高水长",
    "千山暮雪",
    "风轻云淡",
    "一叶知秋",
    "宁静致远",
    "上善若水",
    "厚德载物",
    "天道酬勤",
    "一枕清风",
    "风起长安",
    "半城烟沙",
    "烟雨江南",
    "竹林听雨",
    "煮酒听雨",
    "山河故人",
    "江上清风",
    "山间明月",
    "白衣卿相",
    "清风明月",
    "一念之间",
    "风花雪月",
    "春风十里",
    "醉里挑灯",
    "策马扬鞭",
    "春风得意",
    "人间清醒",
    "风月无边",
    "松花酿酒",
    "春水煎茶",
    "满船清梦",
    "云海归舟",
    "日落大道",
    "夏夜繁星",
    "未来可期",
    "万事胜意",
    "枫桥夜泊",
    "月落乌啼",
    "蒹葭苍苍",
    "在水一方",
    "雨打芭蕉",
    "月下独酌",
    "借酒消愁",
    "风过无痕",
    "云卷云舒",
    "花开花落",
    "潮起潮落",
    "日出东方",
    "星垂平野",
    "沧海一粟",
    "浮生半日",
    "明月入怀",
    "寒江孤影",
    "万里晴空",
    "秋高气爽",
    "烟波浩渺",
    "江山如画",
    "山河无恙",
    "星辰大海",
    "万里长风",
    "一苇渡江",
    "曲径通幽",
    "暗香浮动",
    "踏月而来",
    "乘风归去",
    "沧海月明",
    "长烟落日",
    "孤帆远影",
    "春江水暖",
    "烟花三月",
    "松下问童子",
    "晚来天欲雪",
    "绿蚁新醅酒",
    "红泥小火炉",
)

# 组合式 2+2 清雅网名（仅极小比例补充，并受 theme:combo_2x2 <= 14 全服硬控）
_POETIC_LEFT = (
    "清风",
    "微风",
    "晚风",
    "南风",
    "秋风",
    "春风",
    "明月",
    "烟雨",
    "细雨",
    "落雪",
    "暮云",
    "松风",
    "竹雨",
    "浮云",
    "流水",
    "青衫",
)
_POETIC_RIGHT = (
    "知意",
    "听雨",
    "入梦",
    "归来",
    "无痕",
    "独酌",
    "观海",
    "问茶",
    "寻梅",
    "看花",
    "如故",
    "清欢",
    "依旧",
    "听澜",
)

# 武侠 / 江湖豪气 ID（金庸古龙主角受 franchise:wuxia_hero <= 7 限额）
_WUXIA_CURATED = (
    "一剑封喉",
    "独孤求败",
    "大漠孤烟",
    "天下无双",
    "剑指苍穹",
    "醉卧沙场",
    "闲云野鹤",
    "长歌行",
    "青衫客",
    "破军",
    "七杀",
    "贪狼",
    "玄武",
    "白虎",
    "朱雀",
    "青龙",
    "霸刀",
    "剑圣",
    "无名",
    "过客",
    "浪子",
    "侠客行",
    "逍遥游",
    "问剑",
    "追风",
    "青霜",
    "惊鸿",
    "踏雪",
    "赤兔",
    "苍鹰",
    "孤狼",
    "星火",
    "破晓",
    "沧澜",
    "九霄",
    "凌云",
    "苍穹",
    "无极",
    "太虚",
    "孤影",
    "残阳",
    "西门吹雪",
    "叶孤城",
    "陆小凤",
    "花满楼",
    "楚留香",
    "李寻欢",
    "令狐冲",
    "风清扬",
    "乔峰",
    "杨过",
    "郭靖",
    "扫地僧",
    "东方不败",
    "张三丰",
    "张无忌",
    "黄药师",
    "段誉",
    "虚竹",
    "洪七公",
    "冷锋",
    "步惊云",
    "聂风",
    "纵横四海",
    "傲视群雄",
    "风云再起",
    "龙腾四海",
    "虎啸山林",
    "气吞山河",
    "剑气如虹",
    "刀光剑影",
    "一往无前",
    "血战到底",
    "百战不殆",
    "北城",
    "听风",
    "望月",
    "残月",
    "流云",
    "归途",
    "守夜人",
    "摆渡人",
    "独行侠",
)

# 组合式 2+2 江湖短 ID（仅极小比例补充，并受 theme:combo_2x2 <= 14 全服硬控）
_WUXIA_CITY_VERBS = (
    "问剑",
    "踏雪",
    "听风",
    "醉卧",
    "纵马",
    "横刀",
    "抚琴",
    "煮酒",
    "倚楼",
    "望月",
)
_WUXIA_CITY_REALMS = (
    "长安",
    "江南",
    "洛阳",
    "姑苏",
    "金陵",
    "蜀山",
    "塞北",
    "关山",
    "九州",
    "春秋",
)
_WUXIA_SEA_VERBS = (
    "斩浪",
    "观澜",
    "独步",
    "笑傲",
    "逐月",
    "揽月",
    "御风",
    "仗剑",
    "听涛",
    "纵横",
)
_WUXIA_SEA_REALMS = (
    "天涯",
    "江湖",
    "沧海",
    "青云",
    "四海",
    "九州",
    "八荒",
    "风云",
    "山海",
    "天下",
)

# 接地气的庄园 / 农庄 / 田园 / 地域风情 / 山庄酒馆名
_CLASSICAL_ESTATES = (
    # 田园 / 农场 / 家园实感派
    "一亩三分地",
    "半亩方塘",
    "归园田居",
    "世外桃源",
    "南山农场",
    "农家乐",
    "山里人家",
    "江南人家",
    "大观园",
    "百草园",
    "忘忧谷",
    "逍遥谷",
    "阳光牧场",
    "四合院",
    "平安庄",
    "发财庄",
    "丰收农庄",
    "稻花村",
    "稻花香里",
    "向日葵农场",
    "田园牧歌",
    "青瓦小院",
    "竹篱茅舍",
    "柴门小院",
    "小桥流水",
    "竹海山庄",
    "云深不知处",
    "桃源深处",
    "山水之间",
    "十里桃花",
    "白鹿原",
    "青禾农场",
    "丰年小院",
    "五谷丰登",
    "富贵山庄",
    "吉祥农庄",
    "如意小院",
    "四季农庄",
    "开心农场",
    "阳光小院",
    "悠然南山",
    "采菊东篱",
    "半山小院",
    "林间小屋",
    "溪边农舍",
    "听风小筑",
    "云梦泽",
    "解忧杂货铺",
    "深夜食堂",
    "风车村",
    "向阳村",
    "青山村",
    "绿水村",
    "柳树村",
    "槐花村",
    "石桥村",
    "稻草人农场",
    "黄金牧场",
    "老茶馆",
    "小酒馆",
    "深夜酒馆",
    "忘忧酒馆",
    "醉仙居",
    "聚福楼",
    "大榕树",
    "青石板路",
    # 地域 / 山川 / 烟火风情庄园名（非史书州县表）
    "成都小院",
    "杭州湾",
    "姑苏城外",
    "金陵往事",
    "钱塘潮",
    "天府之国",
    "岭南人家",
    "齐鲁大地",
    "关中大汉",
    "峨眉山月",
    "终南山",
    "武夷山",
    "庐山烟雨",
    "太湖明珠",
    "洞庭湖",
    "雁荡山",
    "长白山",
    "秦岭深处",
    "大理苍山",
    "丽江古城",
    "凤凰古城",
    "乌镇水乡",
    "西湖畔",
    "江南水乡",
    "巴山夜雨",
    "半月湾",
    "翡翠谷",
    # 经典山庄 / 楼阁 / 客栈
    "藏剑山庄",
    "万梅山庄",
    "神剑山庄",
    "绿柳山庄",
    "红叶山庄",
    "翠微山庄",
    "归云庄",
    "听雨轩",
    "望江楼",
    "醉月楼",
    "烟雨楼",
    "岳阳楼",
    "黄鹤楼",
    "滕王阁",
    "白玉京",
    "凌烟阁",
    "麒麟阁",
    "琅琊阁",
    "桃花岛",
    "卧龙岗",
    "杏花村",
    "桃花村",
    "高老庄",
    "聚义庄",
    "清风寨",
    "白马寺",
    "青云观",
    "忠义堂",
    "龙门客栈",
    "同福客栈",
    "悦来客栈",
    "有间客栈",
    "平安客栈",
    "清风茶馆",
    "燕子坞",
    "百花谷",
    "药王谷",
    "蝴蝶谷",
    "醉仙楼",
    "聚贤阁",
    "鸿运庄",
    "安乐窝",
    "太平村",
    "聚宝盆",
    "快活林",
    "无双城",
    "听香水榭",
    "飞马牧场",
    "福威镖局",
    "镇远镖局",
    "天下会",
    "沧浪亭",
    "醉翁亭",
    "爱晚亭",
)

_SCENIC_ESTATE_PREFIXES = (
    "青竹",
    "翠柏",
    "寒梅",
    "幽兰",
    "听雨",
    "望月",
    "栖霞",
    "临水",
    "南山",
    "东篱",
    "桃源",
    "杏林",
    "松风",
    "竹溪",
    "兰亭",
    "清溪",
    "秋水",
    "碧云",
    "晚晴",
    "归云",
    "半山",
    "云栖",
    "溪畔",
    "林间",
    "稻香",
    "麦田",
    "桑梓",
    "榆柳",
    "槐荫",
    "枫林",
    "白鹭",
    "青石",
)
_SCENIC_ESTATE_PREFIX_SET = frozenset(_SCENIC_ESTATE_PREFIXES)

_SCENIC_ESTATE_SUFFIXES = (
    "小院",
    "山庄",
    "别院",
    "雅居",
    "农庄",
    "草堂",
    "书院",
    "庄园",
    "茶舍",
    "幽居",
    "小筑",
    "居",
    "轩",
    "斋",
    "庐",
)

_FAMILY_ESTATE_SUFFIXES_HIGH_OK = (
    "家庄",
    "家大院",
    "家小院",
    "家堡",
    "家寨",
    "家别院",
    "家农庄",
    "氏山庄",
    "氏庄园",
    "家老宅",
    "家竹园",
    "家府",
)
_FAMILY_ESTATE_SUFFIXES_ALL = _FAMILY_ESTATE_SUFFIXES_HIGH_OK + ("家村", "家屯")

# 词根提取与旧版模板检测常量
_STEM_TRAILING_MANOR_SUFFIXES = (
    "的庄园",
    "的小院",
    "的山庄",
    "大院",
    "庄园",
    "山庄",
    "小院",
    "农庄",
    "别院",
    "草堂",
    "雅居",
    "书院",
    "茶舍",
    "幽居",
    "小筑",
    "田庄",
    "农场",
    "牧场",
    "老宅",
    "竹园",
)
_SCENIC_SINGLE_CHAR_SUFFIXES = frozenset({"居", "轩", "斋", "庐", "阁", "堂", "庄"})
_TRAILING_ASCII_TAIL_RE = re.compile(r"(?:_[a-z0-9]{1,5}|[0-9]+)$", re.IGNORECASE)
_LONG_ZH_WITH_DIGITS_RE = re.compile(r"^[\u4e00-\u9fa5]{4,}[0-9]+$")

# 残留机器味特征（用于 legacy 检测与回归守卫）
_MIXED_CASE_GIBBERISH_RE = re.compile(r"^[A-Z]{2,3}(?:_[a-z]|[a-z])$")
_MECHANICAL_UNDERSCORE_TAIL_RE = re.compile(r"^[a-zA-Z]+_(?:[a-z]|pro|gg|go|cn)$", re.IGNORECASE)
_CONSONANT_SOUP_RE = re.compile(r"^[bcdfghjklmnpqrstvwxz]{4,}$", re.IGNORECASE)
_LATIN_DE_MANOR_RE = re.compile(r"^([a-zA-Z]+)的庄园$")
_INITIALS_WITH_DIGITS_RE = re.compile(r"^[bcdfghjklmnpqrstvwxyz]{2,3}[0-9]+$", re.IGNORECASE)

# 历史旧版明显机器味特征词（用于 rename_virtual_players --scope legacy）
_LEGACY_ROBOTIC_MARKERS = (
    "补给站",
    "观察哨",
    "后花园",
    "避风港",
    "集合点",
    "快乐屋",
    "快乐老家",
    "不掉线",
    "正在赶路",
    "上线随便玩",
    "随便玩",
    "明天再说",
    "来收菜",
    "奶茶续命",
    "菜但爱玩",
    "一键收菜",
    "低调发财",
    "不急着赢",
    "余额不足",
    "夜猫子小筑",
    "晚睡的",
    "路过的",
    "长风的庄园",
    "云舟的庄园",
    "少卿的庄园",
    "知微的庄园",
    "映雪的庄园",
    "明渊的庄园",
    "景行的庄园",
    "问渠的庄园",
    "清远的庄园",
    "青岚的庄园",
    "枕霞",
    "bot_",
    "ladder_",
)

_LEGACY_ENCYCLOPEDIA_EXACT = frozenset(
    {
        # 旧版史书县城/州府/山头
        "登州城",
        "郓城县",
        "阳谷县",
        "清河县",
        "并州城",
        "冀州城",
        "徐州城",
        "兖州城",
        "豫州城",
        "益州城",
        "交州城",
        "凉州城",
        "幽州城",
        "云州城",
        "孟州城",
        "汴京城",
        "大名府",
        "沧州城",
        "江州城",
        "青州城",
        "延安府",
        "渭州城",
        "太原府",
        "汉中府",
        "建康府",
        "临安府",
        "广州府",
        "成都府",
        "泉州港",
        "对影山",
        "枯树山",
        "芒砀山",
        "揭阳岭",
        "十字坡",
        "清凉寺",
        "曾头市",
        "祝家庄",
        "扈家庄",
        "柴进庄",
        "史家庄",
        # 旧版冷门金庸配角/职业表
        "探花郎",
        "状元郎",
        "榜眼",
        "进士",
        "举人",
        "秀才",
        "打渔郎",
        "卖炭翁",
        "说书人",
        "店小二",
        "捕快",
        "神捕",
        "镖师",
        "牧童",
        "樵夫",
        "掌门人",
        "总镖头",
        "大当家",
        "二当家",
        "庄园主",
        "公孙绿萼",
        "不戒和尚",
        "秃笔翁",
        "丹青生",
        "黄钟公",
        "黑白子",
        "桃谷六仙",
        "江南七怪",
        "全真七子",
        "武当七侠",
        "说不得",
        "彭莹玉",
        "铁冠道人",
        "冷谦",
        "布袋和尚",
        "白眉鹰王",
        "青翼蝠王",
        "紫衫龙王",
        "金毛狮王",
        "光明左使",
        "逍遥二仙",
        "黄河老祖",
        "祖千秋",
        "老头子",
        "平一指",
        "田伯光",
        "丁敏君",
        "纪晓芙",
        "殷离",
        "瑛姑",
        "华筝",
        "穆念慈",
        "程灵素",
        "袁紫衣",
        "沐剑屏",
        "建宁",
        "方怡",
        "曾柔",
        "温青青",
        "霍青桐",
        "香香公主",
        "曲非烟",
        "蓝凤凰",
        "陆无双",
        "钟灵",
        "木婉清",
        # 旧版连排菜谱/茶谱
        "白切鸡",
        "盐水鸭",
        "老鸭汤",
        "排骨汤",
        "泡椒凤爪",
        "酸菜鱼",
        "水煮鱼",
        "毛血旺",
        "回锅肉",
        "宫保鸡丁",
        "鱼香肉丝",
        "糖醋里脊",
        "锅包肉",
        "梅菜扣肉",
        "东坡肉",
        "叫花鸡",
        "乌龙茶",
        "茉莉花茶",
        "大红袍",
        "铁观音",
        "普洱茶",
        "豆浆油条",
        "胡辣汤",
        "热干面",
        "刀削面",
        "油泼面",
        "炸酱面",
        "阳春面",
        "牛肉面",
        "黄焖鸡米饭",
        "扬州炒饭",
        "煲仔饭",
        "盖浇饭",
        "凉皮肉夹馍",
        "奥特曼打怪兽",
        "黑猫警长",
        "葫芦娃",
        "皮卡丘",
        "干脆面",
        # 旧版网游职业表 / 门派表 / 称号表
        "寒冰射手",
        "烈焰战神",
        "暗夜骑士",
        "疾风剑豪",
        "暗影刺客",
        "圣光骑士",
        "狂战士",
        "大法师",
        "华山派",
        "衡山派",
        "恒山派",
        "泰山派",
        "嵩山派",
        "青城派",
        "峨眉派",
        "昆仑派",
        "崆峒派",
        "隐士",
        "居士",
        "道长",
        "大师",
        "长老",
        "护法",
        "堂主",
        "舵主",
        "帮主",
        "盟主",
        "教主",
        "城主",
        "岛主",
        "谷主",
        "寨主",
        "堡主",
        "馆主",
        "楼主",
        "阁主",
    }
)

_HIGH_BAND_DISALLOWED_NAMES = frozenset(_MODERN_LOW_BAND_ONLY)
_COMMON_SURNAME_SET = frozenset(_COMMON_SURNAMES)
_VALID_LAO_WORDS = frozenset({"老农", "老兵", "老板", "老乡", "老铁", "老友"})
_DA_PREFIX_CHAR_SET = frozenset(_DA_PREFIX_CHARS)
_SURNAME_HONORIFIC_SET = frozenset(_SURNAME_HONORIFICS)
_FAMILY_SUFFIX_SET = frozenset(_FAMILY_ESTATE_SUFFIXES_ALL)
_ESTATE_DIVERSITY_SUFFIXES = (
    "的庄园",
    "的小院",
    "的山庄",
    "山庄",
    "小院",
    "农庄",
    "别院",
    "草堂",
    "雅居",
    "书院",
    "茶舍",
    "幽居",
    "小筑",
    "庄园",
    "农场",
    "牧场",
    "客栈",
)
_ESTATE_DIVERSITY_SUFFIX_SET = frozenset(_ESTATE_DIVERSITY_SUFFIXES)
_COLLOQUIAL_LEAD_CHARS = frozenset({"小", "老", "大", "阿"})

# 主题与作品分桶集合（用于全服防「百科全员点名」与防 2+2 矩阵扎堆）
_FRUIT_FOOD_SET = frozenset(_EVERYDAY_FOOD_FRUIT_NAMES)
_FEMALE_NAME_SET = frozenset(_EVERYDAY_FEMALE_NAMES)
_PET_SET = frozenset(_MODERN_PETS)
_NAMING_FATIGUE_SET = frozenset(_MODERN_NAMING_FATIGUE)
_ANIME_GAME_SET = frozenset(_MODERN_ANIME_GAME)
_HISTORY_PERSON_SET = frozenset(_HISTORY_PERSONS)
_FLORA_SET = frozenset(_FLORA_PLANT_NAMES)
_POETIC_LEFT_SET = frozenset(_POETIC_LEFT)
_POETIC_RIGHT_SET = frozenset(_POETIC_RIGHT)
_WUXIA_CITY_VERB_SET = frozenset(_WUXIA_CITY_VERBS)
_WUXIA_CITY_REALM_SET = frozenset(_WUXIA_CITY_REALMS)
_WUXIA_SEA_VERB_SET = frozenset(_WUXIA_SEA_VERBS)
_WUXIA_SEA_REALM_SET = frozenset(_WUXIA_SEA_REALMS)
_CURATED_ZH4_SET = frozenset(
    name
    for pool in (_POETIC_STANDALONE, _WUXIA_CURATED, _HISTORY_IDIOMS_CHUNQIU, _CLASSICAL_ESTATES)
    for name in pool
    if len(name) == 4
)

_FRANCHISE_BY_NAME: dict[str, str] = {
    # 战国四公子（至多 1 个）
    "信陵君": "franchise:zhanguo4",
    "春申君": "franchise:zhanguo4",
    "孟尝君": "franchise:zhanguo4",
    "平原君": "franchise:zhanguo4",
    # 灌篮高手（至多 2 个）
    "樱木花道": "franchise:slamdunk",
    "流川枫": "franchise:slamdunk",
    "三井寿": "franchise:slamdunk",
    "仙道彰": "franchise:slamdunk",
    # 海贼王（至多 2 个）
    "索隆": "franchise:onepiece",
    "路飞": "franchise:onepiece",
    "香克斯": "franchise:onepiece",
    # 火影（至多 2 个）
    "卡卡西": "franchise:naruto",
    "宇智波鼬": "franchise:naruto",
    "自来也": "franchise:naruto",
    # 宝可梦（至多 2 个）
    "喷火龙": "franchise:pokemon",
    "耿鬼": "franchise:pokemon",
    "可达鸭": "franchise:pokemon",
    "卡比兽": "franchise:pokemon",
    # 拳皇（至多 1 个）
    "八神庵": "franchise:kof",
    "草薙京": "franchise:kof",
    "不知火舞": "franchise:kof",
    # LOL（至多 3 个）
    "德玛西亚": "franchise:lol",
    "盖伦": "franchise:lol",
    "亚索": "franchise:lol",
    "盲僧": "franchise:lol",
    "提莫": "franchise:lol",
    "泉水指挥官": "franchise:lol",
    "峡谷先锋": "franchise:lol",
    # 四大名楼/名亭（至多 2 个）
    "岳阳楼": "franchise:pavilions",
    "黄鹤楼": "franchise:pavilions",
    "滕王阁": "franchise:pavilions",
    "醉翁亭": "franchise:pavilions",
    "沧浪亭": "franchise:pavilions",
    "爱晚亭": "franchise:pavilions",
    # 金庸古龙主角（至多 7 个）
    "西门吹雪": "franchise:wuxia_hero",
    "叶孤城": "franchise:wuxia_hero",
    "陆小凤": "franchise:wuxia_hero",
    "花满楼": "franchise:wuxia_hero",
    "楚留香": "franchise:wuxia_hero",
    "李寻欢": "franchise:wuxia_hero",
    "令狐冲": "franchise:wuxia_hero",
    "风清扬": "franchise:wuxia_hero",
    "乔峰": "franchise:wuxia_hero",
    "杨过": "franchise:wuxia_hero",
    "郭靖": "franchise:wuxia_hero",
    "扫地僧": "franchise:wuxia_hero",
    "东方不败": "franchise:wuxia_hero",
    "张三丰": "franchise:wuxia_hero",
    "张无忌": "franchise:wuxia_hero",
    "黄药师": "franchise:wuxia_hero",
    "段誉": "franchise:wuxia_hero",
    "虚竹": "franchise:wuxia_hero",
    "洪七公": "franchise:wuxia_hero",
}

# 每 ~1,000 虚拟庄园的模板/前后缀/主题软上限（超出千人规模自动等比放宽，极端饱和时降级）
_BASE_DIVERSITY_CAPS: dict[str, int] = {
    "shape:digit": 58,
    "shape:ascii": 115,
    "shape:underscore": 14,
    "shape:bare_initials": 3,
    "shape:initials_num": 10,
    "shape:keyboard": 3,
    "prefix:mr": 2,
    "lead:小": 22,
    "lead:老": 15,
    "lead:大": 15,
    "lead:阿": 12,
    "lead_short:小": 14,
    "lead_short:老": 12,
    "lead_short:大": 10,
    "lead_short:阿": 10,
    "hon:any": 16,
    "hon:总": 2,
    "hon:哥": 3,
    "hon:姐": 3,
    "hon:叔": 3,
    "hon:少": 2,
    "hon:老板": 3,
    "hon:大叔": 2,
    "hon:掌柜": 2,
    "fam:any": 20,
    "est:的庄园": 16,
    # 主题与作品防全员点名限额
    "theme:fruit_food": 14,
    "theme:female_name": 24,
    "theme:wordplay": 3,
    "theme:pet": 12,
    "theme:naming_fatigue": 7,
    "theme:anime_game": 20,
    "theme:history_person": 18,
    "theme:flora": 10,
    "theme:combo_2x2": 14,
    "theme:scenic_3char": 8,
    "franchise:zhanguo4": 1,
    "franchise:slamdunk": 2,
    "franchise:onepiece": 2,
    "franchise:naruto": 2,
    "franchise:pokemon": 2,
    "franchise:kof": 1,
    "franchise:lol": 3,
    "franchise:pavilions": 2,
    "franchise:wuxia_hero": 7,
}


def _is_pure_cjk(text: str) -> bool:
    return bool(text) and all("\u4e00" <= ch <= "\u9fff" for ch in text)


def _is_synthetic_combo_zh4(cleaned: str) -> bool:
    if len(cleaned) != 4 or not _is_pure_cjk(cleaned) or cleaned in _CURATED_ZH4_SET:
        return False
    left, right = cleaned[:2], cleaned[2:]
    return (
        (left in _POETIC_LEFT_SET and right in _POETIC_RIGHT_SET)
        or (left in _WUXIA_CITY_VERB_SET and right in _WUXIA_CITY_REALM_SET)
        or (left in _WUXIA_SEA_VERB_SET and right in _WUXIA_SEA_REALM_SET)
    )


def _extract_diversity_buckets(name: str) -> tuple[str, ...]:
    """为庄园名提取用于全服去聚类与主题限额的轻量特征桶（兼容原名与全小写名）。"""
    cleaned = str(name or "").strip()
    if not cleaned:
        return ()
    lowered = cleaned.lower()
    buckets: list[str] = []

    if any(ch.isdigit() for ch in cleaned):
        buckets.append("shape:digit")
    if cleaned.isascii():
        buckets.append("shape:ascii")
        if lowered.startswith(_KEYBOARD_PREFIXES) and any(ch.isdigit() for ch in cleaned):
            buckets.append("shape:keyboard")
        elif _INITIALS_WITH_DIGITS_RE.match(cleaned):
            buckets.append("shape:initials_num")
    if "_" in cleaned:
        buckets.append("shape:underscore")

    if lowered.startswith("mr") and len(cleaned) >= 3 and (not cleaned[2].isascii() or cleaned[2] == "_"):
        buckets.append("prefix:mr")

    if cleaned.isascii() and cleaned.isalpha() and len(cleaned) <= 3 and not any(v in lowered for v in "aeiou"):
        buckets.append("shape:bare_initials")

    first = cleaned[0]
    if first in _COLLOQUIAL_LEAD_CHARS:
        buckets.append(f"lead:{first}")
        if len(cleaned) <= 3:
            buckets.append(f"lead_short:{first}")

    if first in _COMMON_SURNAME_SET and len(cleaned) in {2, 3}:
        rest = cleaned[1:]
        if rest in _SURNAME_HONORIFIC_SET:
            buckets.append("hon:any")
            buckets.append(f"hon:{rest}")

    if first in _COMMON_SURNAME_SET and len(cleaned) in {3, 4}:
        rest = cleaned[1:]
        if rest in _FAMILY_SUFFIX_SET:
            buckets.append("fam:any")
            buckets.append(f"fam:{rest}")
            buckets.append(f"fam_surname:{first}")

    for suffix in _ESTATE_DIVERSITY_SUFFIXES:
        if cleaned.endswith(suffix) and len(cleaned) > len(suffix):
            if suffix in {"的庄园", "的小院", "的山庄"}:
                buckets.append("est:的庄园")
            else:
                buckets.append(f"est:{suffix}")
            break

    if len(cleaned) == 3 and cleaned[-1] in _SCENIC_SINGLE_CHAR_SUFFIXES and cleaned[:2] in _SCENIC_ESTATE_PREFIX_SET:
        buckets.append("theme:scenic_3char")

    if len(cleaned) == 4 and _is_pure_cjk(cleaned):
        buckets.append(f"zh4_pre:{cleaned[:2]}")
        if cleaned[2:] not in _ESTATE_DIVERSITY_SUFFIX_SET:
            buckets.append(f"zh4_suf:{cleaned[2:]}")
        if _is_synthetic_combo_zh4(cleaned):
            buckets.append("theme:combo_2x2")

    # 主题与作品限额桶（按去尾词根也匹配一次，防止挂了数字逃逸限额）
    stem_for_theme = extract_manor_name_stem(cleaned)
    for probe in (cleaned, stem_for_theme):
        if not probe:
            continue
        if probe in _FRUIT_FOOD_SET:
            buckets.append("theme:fruit_food")
            break
        if probe in _FEMALE_NAME_SET:
            buckets.append("theme:female_name")
            break
        if probe in _WORDPLAY_SURNAMES:
            buckets.append("theme:wordplay")
            break
        if probe in _PET_SET:
            buckets.append("theme:pet")
            break
        if probe in _NAMING_FATIGUE_SET:
            buckets.append("theme:naming_fatigue")
            break
        if probe in _ANIME_GAME_SET:
            buckets.append("theme:anime_game")
            break
        if probe in _HISTORY_PERSON_SET:
            buckets.append("theme:history_person")
            break
        if probe in _FLORA_SET:
            buckets.append("theme:flora")
            break

    franchise = _FRANCHISE_BY_NAME.get(cleaned) or _FRANCHISE_BY_NAME.get(stem_for_theme)
    if franchise:
        buckets.append(franchise)

    return tuple(buckets)


def _bucket_cap(bucket: str, *, scale: int) -> int:
    if bucket in _BASE_DIVERSITY_CAPS:
        return _BASE_DIVERSITY_CAPS[bucket] * scale
    if bucket.startswith("fam_surname:"):
        return 1 * scale
    if bucket.startswith("zh4_pre:") or bucket.startswith("zh4_suf:"):
        return 2 * scale
    if bucket.startswith("fam:"):
        return (3 if bucket == "fam:家庄" else 2) * scale
    if bucket.startswith("est:"):
        return 5 * scale
    return 10 * scale


class ManorNameDiversityTracker:
    """全服庄园名分布计数器：防止同前缀、同后缀、2+2 组合矩阵或单一主题全员点名扎堆。"""

    def __init__(self, *, total_count: int = 0, bucket_counts: dict[str, int] | None = None) -> None:
        self.total_count = total_count
        self._counts: dict[str, int] = dict(bucket_counts) if bucket_counts else {}

    @classmethod
    def from_names(cls, names: Iterable[str]) -> ManorNameDiversityTracker:
        tracker = cls()
        for name in names:
            tracker.add(name)
        return tracker

    def add(self, name: str) -> None:
        cleaned = str(name or "").strip()
        if not cleaned:
            return
        self.total_count += 1
        for bucket in _extract_diversity_buckets(cleaned):
            self._counts[bucket] = self._counts.get(bucket, 0) + 1

    def allows(self, candidate: str) -> bool:
        scale = max(1, (self.total_count // 1100) + 1)
        for bucket in _extract_diversity_buckets(candidate):
            if self._counts.get(bucket, 0) >= _bucket_cap(bucket, scale=scale):
                return False
        return True


def _pick_natural_number_tail(rng: random.Random, *, allow_four_digit: bool = True) -> str:
    """生成真实玩家会用的数字尾缀（出生年份、MMDD 生日、吉利短数字，杜绝无意义随机三位数）。"""
    roll = rng.random()
    if roll < 0.44:
        year_two = rng.choice((*range(82, 100), *range(0, 6)))
        return f"{year_two:02d}"
    if roll < 0.72 and allow_four_digit:
        if rng.random() < 0.62:
            month = rng.randint(1, 12)
            day = rng.randint(1, 28)
            return f"{month:02d}{day:02d}"
        return str(rng.randint(1984, 2003))
    if roll < 0.94:
        return rng.choice(
            ("66", "88", "99", "77", "07", "08", "09", "13", "23", "24", "520", "666", "777", "888", "168", "007")
        )
    return rng.choice(("6", "7", "8", "9"))


def _append_natural_number(base: str, rng: random.Random, *, max_len: int = 12) -> str:
    allow_four = len(base) + 4 <= max_len
    tail = _pick_natural_number_tail(rng, allow_four_digit=allow_four)
    if len(base) + len(tail) <= max_len:
        return f"{base}{tail}"
    short_tail = f"{rng.choice((*range(85, 100), *range(0, 5))):02d}"
    if len(base) + len(short_tail) <= max_len:
        return f"{base}{short_tail}"
    return base[: max_len - 2] + short_tail


def _combine_without_overlap(
    left_pool: tuple[str, ...],
    right_pool: tuple[str, ...],
    rng: random.Random,
) -> str:
    for _ in range(12):
        left = rng.choice(left_pool)
        right = rng.choice(right_pool)
        if not (set(left) & set(right)):
            return f"{left}{right}"
    return f"{rng.choice(left_pool)}{rng.choice(right_pool)}"


def _generate_pinyin_initials(rng: random.Random) -> str:
    for _ in range(16):
        length = 3 if rng.random() < 0.85 else 2
        chars = [rng.choice(_PINYIN_SURNAME_INITIALS)]
        chars.extend(rng.choice(_PINYIN_GIVEN_INITIALS) for _ in range(length - 1))
        initials = "".join(chars)
        if any(bad in initials for bad in _FORBIDDEN_INITIAL_SUBSTRINGS):
            continue
        return initials
    return "wzy"


def _is_high_band(prestige_band: str | None) -> bool:
    return bool(prestige_band and str(prestige_band).strip().lower() in HIGH_PRESTIGE_BANDS)


def _is_low_band(prestige_band: str | None) -> bool:
    return bool(prestige_band and str(prestige_band).strip().lower() in LOW_PRESTIGE_BANDS)


def select_manor_name_style(roll: float, *, prestige_band: str | None = None) -> str:
    """按声望段校准风格权重；庄园名以中文自然网名、历史江湖雅号与田园山庄为主，少量英文/拼音。"""
    if _is_low_band(prestige_band):
        if roll < 0.20:
            return "everyday"
        if roll < 0.35:
            return "latin"
        if roll < 0.60:
            return "modern"
        if roll < 0.82:
            return "nickname"
        return "classical"

    if _is_high_band(prestige_band):
        if roll < 0.14:
            return "everyday"
        if roll < 0.24:
            return "latin"
        if roll < 0.43:
            return "modern"
        if roll < 0.78:
            return "nickname"
        return "classical"

    if roll < 0.18:
        return "everyday"
    if roll < 0.30:
        return "latin"
    if roll < 0.53:
        return "modern"
    if roll < 0.80:
        return "nickname"
    return "classical"


def _build_everyday_candidate(rng: random.Random, *, prestige_band: str | None = None) -> str:
    high_band = _is_high_band(prestige_band)
    roll = rng.random()
    if roll < 0.46:
        base = rng.choice(_EVERYDAY_CORE_NAMES)
    elif roll < 0.55:
        base = rng.choice(_EVERYDAY_FEMALE_NAMES if not high_band or rng.random() < 0.55 else _EVERYDAY_CORE_NAMES)
    elif roll < 0.61:
        base = rng.choice(_EVERYDAY_FOOD_FRUIT_NAMES if not high_band or rng.random() < 0.35 else _EVERYDAY_CORE_NAMES)
    elif roll < 0.64:
        return rng.choice(_WORDPLAY_SURNAME_TUPLE)
    elif roll < 0.75:
        prefix = "老" if rng.random() < 0.55 else "小"
        base = f"{prefix}{rng.choice(_COMMON_SURNAMES)}"
    elif roll < 0.85:
        sub = rng.random()
        if sub < 0.36:
            base = f"阿{rng.choice(_A_PREFIX_CHARS)}"
        elif sub < 0.66:
            base = f"大{rng.choice(_DA_PREFIX_CHARS)}"
        else:
            base = f"小{rng.choice(_XIAO_PREFIX_CHARS)}"
    elif roll < 0.93:
        base = f"{rng.choice(_COMMON_SURNAMES)}{rng.choice(_SURNAME_HONORIFICS)}"
    else:
        return rng.choice(_MIXED_ZH_LATIN)

    tail_roll = rng.random()
    manor_suffix_prob = 0.08 if _is_low_band(prestige_band) else 0.03
    if tail_roll < manor_suffix_prob and (
        base in _NATURAL_DE_MANOR_OWNERS
        or (len(base) == 2 and base[0] in {"老", "小"} and base[1] in _COMMON_SURNAME_SET)
    ):
        return f"{base}的庄园"
    # 仅给接地气称呼极低概率附带出生年/吉利短数字，绝不给文艺名/女名乱挂随机数字
    if tail_roll < manor_suffix_prob + 0.04 and (
        base in _EVERYDAY_DIGIT_OK_BASES or (len(base) == 2 and base[0] in {"老", "小", "大", "阿"})
    ):
        short_num = _pick_natural_number_tail(rng, allow_four_digit=False)
        return f"{base}{short_num}"
    return base


def _build_latin_candidate(rng: random.Random, *, prestige_band: str | None = None) -> str:
    roll = rng.random()
    keyboard_cutoff = 0.02 if _is_low_band(prestige_band) else (0.0 if _is_high_band(prestige_band) else 0.008)

    if roll < keyboard_cutoff:
        prefix = rng.choice(_KEYBOARD_PREFIXES)
        return f"{prefix}{rng.choice(('123', '1234', '666', '888', '520', '9527'))}"

    if roll < keyboard_cutoff + 0.08:
        initials = _generate_pinyin_initials(rng)
        if rng.random() < 0.14 and len(initials) == 3:
            return initials.upper() if rng.random() < 0.45 else initials
        return _append_natural_number(initials, rng)

    if roll < keyboard_cutoff + 0.50:
        handle = rng.choice(_PINYIN_HANDLES)
        if rng.random() < 0.24:
            handle = handle.capitalize()
        if rng.random() < 0.85:
            return handle
        return _append_natural_number(handle, rng)

    sub = rng.random()
    if sub < 0.13:
        first_name = rng.choice(_HUMAN_FIRST_NAMES)
        if rng.random() < 0.35:
            first_name = first_name.lower()
        surname = rng.choice(_COMMON_PINYIN_SURNAMES)
        candidate = f"{first_name}_{surname}"
        if len(candidate) <= 12:
            return candidate
        return first_name
    if sub < 0.19 and not _is_high_band(prestige_band):
        first_name = rng.choice(_HUMAN_FIRST_NAMES)
        if len(first_name) <= 6:
            return f"{first_name}的庄园"
    handle = rng.choice(_LATIN_HANDLES)
    if rng.random() < 0.32:
        handle = handle.lower()
    if sub < 0.90:
        return handle
    return _append_natural_number(handle, rng)


def _build_modern_candidate(rng: random.Random, *, prestige_band: str | None = None) -> str:
    if _is_low_band(prestige_band) and rng.random() < 0.22:
        return rng.choice(_MODERN_LOW_BAND_ONLY)
    high_band = _is_high_band(prestige_band)
    roll = rng.random()
    if roll < 0.72:
        base = rng.choice(_MODERN_SLG_LIFE)
    elif roll < 0.84:
        base = rng.choice(_MODERN_ANIME_GAME)
    elif roll < 0.93:
        base = rng.choice(_MODERN_PETS if not high_band or rng.random() < 0.45 else _MODERN_SLG_LIFE)
    else:
        base = rng.choice(_MODERN_NAMING_FATIGUE)

    if base in _MODERN_SHORT_NUM_OK and rng.random() < 0.03:
        short_num = _pick_natural_number_tail(rng, allow_four_digit=False)
        return f"{base}{short_num}"
    return base


def _build_nickname_candidate(rng: random.Random, *, prestige_band: str | None = None) -> str:
    high_band = _is_high_band(prestige_band)
    roll = rng.random()
    if roll < 0.44:
        return rng.choice(_POETIC_STANDALONE)
    if roll < 0.62:
        return rng.choice(_HISTORY_IDIOMS_CHUNQIU)
    if roll < 0.71:
        return rng.choice(_HISTORY_PERSONS)
    if roll < 0.90:
        return rng.choice(_WUXIA_CURATED)
    if roll < 0.94:
        return rng.choice(_FLORA_PLANT_NAMES if not high_band or rng.random() < 0.30 else _POETIC_STANDALONE)
    if roll < 0.97:
        return _combine_without_overlap(_POETIC_LEFT, _POETIC_RIGHT, rng)
    if roll < 0.985:
        return _combine_without_overlap(_WUXIA_CITY_VERBS, _WUXIA_CITY_REALMS, rng)
    return _combine_without_overlap(_WUXIA_SEA_VERBS, _WUXIA_SEA_REALMS, rng)


def _build_classical_candidate(rng: random.Random, *, prestige_band: str | None = None) -> str:
    roll = rng.random()
    if roll < 0.60:
        return rng.choice(_CLASSICAL_ESTATES)
    if roll < 0.80:
        return _combine_without_overlap(_SCENIC_ESTATE_PREFIXES, _SCENIC_ESTATE_SUFFIXES, rng)
    if roll < 0.92:
        suffix_pool = _FAMILY_ESTATE_SUFFIXES_HIGH_OK if _is_high_band(prestige_band) else _FAMILY_ESTATE_SUFFIXES_ALL
        return f"{rng.choice(_COMMON_SURNAMES)}{rng.choice(suffix_pool)}"
    if rng.random() < 0.40:
        owner = f"{rng.choice(('老', '小'))}{rng.choice(_COMMON_SURNAMES)}"
    else:
        owner = rng.choice(_NATURAL_DE_MANOR_OWNERS)
    suffix = "的庄园" if _is_low_band(prestige_band) or rng.random() < 0.70 else "小院"
    return f"{owner}{suffix}"


def build_manor_name_candidate(
    rng: random.Random,
    *,
    style: str,
    variant: int = 0,
    prestige_band: str | None = None,
) -> str:
    """按指定风格生成单条高拟真庄园名。`variant` 保留用于兼容旧调用签名。"""
    del variant
    if style == "everyday":
        return _build_everyday_candidate(rng, prestige_band=prestige_band)
    if style == "latin":
        return _build_latin_candidate(rng, prestige_band=prestige_band)
    if style == "modern":
        return _build_modern_candidate(rng, prestige_band=prestige_band)
    if style == "nickname":
        return _build_nickname_candidate(rng, prestige_band=prestige_band)
    if style == "classical":
        return _build_classical_candidate(rng, prestige_band=prestige_band)
    raise ValueError(f"Unsupported bot manor name style: {style}")


def fallback_manor_name_candidate(rng: random.Random, *, prestige_band: str | None = None) -> str:
    """极端高占用时的自然兜底候选，仍避免出现明显系统标记。"""
    del prestige_band
    pick = rng.random()
    if pick < 0.35:
        base = _generate_pinyin_initials(rng)
    elif pick < 0.70:
        base = rng.choice(_LATIN_HANDLES).lower() if rng.random() < 0.5 else rng.choice(_PINYIN_HANDLES)
    else:
        base = rng.choice(_EVERYDAY_CORE_NAMES)
    suffix_num = _pick_natural_number_tail(rng, allow_four_digit=True)
    trimmed = base[: max(2, 12 - len(suffix_num))]
    return f"{trimmed}{suffix_num}"


def extract_manor_name_stem(name: str) -> str:
    """提取庄园名核心词根，防止同服出现「探花郎02 / 探花郎666」「稻香居 / 稻香山庄」「Alex / Alex_chen」等双胞胎。"""
    normalized = str(name or "").strip().lower()
    if not normalized:
        return ""

    stem = normalized
    for _ in range(2):
        stripped_ascii = _TRAILING_ASCII_TAIL_RE.sub("", stem)
        if len(stripped_ascii) >= 2:
            stem = stripped_ascii
        for suffix in _STEM_TRAILING_MANOR_SUFFIXES:
            if stem.endswith(suffix) and len(stem) - len(suffix) >= 2:
                stem = stem[: -len(suffix)]
                break
        if len(stem) == 3 and stem[-1] in _SCENIC_SINGLE_CHAR_SUFFIXES and stem[:2] in _SCENIC_ESTATE_PREFIX_SET:
            stem = stem[:2]
    return stem


def generate_unique_manor_name(
    rng: random.Random,
    *,
    existing_names_lower: set[str],
    existing_stems: set[str],
    prestige_band: str | None = None,
    max_attempts: int = 400,
    validator: Callable[[str], tuple[bool, str]] | None = None,
    diversity_tracker: ManorNameDiversityTracker | None = None,
) -> str:
    """在内存占用集合内生成合法、全服唯一、不撞词根且无模板/主题扎堆的高拟真庄园名。"""
    if validator is None:
        from gameplay.services.manor.naming import validate_manor_name

        validator = validate_manor_name

    tracker = (
        diversity_tracker
        if diversity_tracker is not None
        else ManorNameDiversityTracker.from_names(existing_names_lower)
    )
    strict_diversity_attempts = max(1, int(max_attempts * 0.80))

    for attempt in range(max_attempts):
        style = select_manor_name_style(rng.random(), prestige_band=prestige_band)
        candidate = build_manor_name_candidate(
            rng,
            style=style,
            variant=attempt,
            prestige_band=prestige_band,
        )
        is_valid, _error = validator(candidate)
        if not is_valid:
            continue
        lowered = candidate.lower()
        stem = extract_manor_name_stem(candidate)
        if lowered in existing_names_lower or (stem and stem in existing_stems):
            continue
        if attempt < strict_diversity_attempts and not tracker.allows(candidate):
            continue
        if diversity_tracker is not None:
            diversity_tracker.add(candidate)
        return candidate

    # 词根池极端饱和时放宽词根去重，仍严格保证全名唯一
    for _ in range(max_attempts):
        candidate = fallback_manor_name_candidate(rng, prestige_band=prestige_band)
        is_valid, _error = validator(candidate)
        if not is_valid:
            continue
        if candidate.lower() not in existing_names_lower:
            if diversity_tracker is not None:
                diversity_tracker.add(candidate)
            return candidate

    raise RuntimeError("Failed to generate a unique bot manor name")


def is_legacy_or_robotic_manor_name(
    name: str,
    *,
    prestige_band: str | None = None,
    existing_stem_counts: Mapping[str, int] | None = None,
) -> bool:
    """识别明显旧模板、百科词库味、不自然拼接、段位违和或同词根撞车的虚拟庄园名。"""
    cleaned = str(name or "").strip()
    if not cleaned:
        return True
    lowered = cleaned.lower()
    if any(marker in lowered for marker in _LEGACY_ROBOTIC_MARKERS):
        return True
    if _LONG_ZH_WITH_DIGITS_RE.match(cleaned):
        return True
    if _MIXED_CASE_GIBBERISH_RE.match(cleaned):
        return True
    if _MECHANICAL_UNDERSCORE_TAIL_RE.match(cleaned):
        return True
    if _CONSONANT_SOUP_RE.match(cleaned):
        return True

    latin_de_match = _LATIN_DE_MANOR_RE.match(cleaned)
    if latin_de_match and latin_de_match.group(1).lower() not in _HUMAN_FIRST_NAME_LOWER_SET:
        return True

    stem = extract_manor_name_stem(cleaned)
    if cleaned in _LEGACY_ENCYCLOPEDIA_EXACT or stem in _LEGACY_ENCYCLOPEDIA_EXACT:
        return True

    # 检查旧版「老/大 + 非自然汉字」拼接（如 老西、老晨88、大阳、老鑫33；保留 老K / 老A / 大D / 老农）
    if len(stem) == 2 and "\u4e00" <= stem[1] <= "\u9fff":
        if stem[0] == "老" and stem[1] not in _COMMON_SURNAME_SET and stem not in _VALID_LAO_WORDS:
            return True
        if stem[0] == "大" and stem[1] not in _DA_PREFIX_CHAR_SET:
            return True

    # 高段位违和萌新梗
    if _is_high_band(prestige_band) and (cleaned in _HIGH_BAND_DISALLOWED_NAMES or stem in _HIGH_BAND_DISALLOWED_NAMES):
        return True

    # 同服重复词根（如 探花郎02 / 探花郎666、稻香居 / 稻香山庄）
    if existing_stem_counts is not None and stem and existing_stem_counts.get(stem, 0) > 1:
        return True

    return False


__all__ = [
    "HIGH_PRESTIGE_BANDS",
    "LOW_PRESTIGE_BANDS",
    "ManorNameDiversityTracker",
    "build_manor_name_candidate",
    "extract_manor_name_stem",
    "fallback_manor_name_candidate",
    "generate_unique_manor_name",
    "is_legacy_or_robotic_manor_name",
    "select_manor_name_style",
]
