"""阿拉丁神灯许愿选项、递进对话与灯神奇遇服务。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from common.utils.random_utils import weighted_random_choice
from core.exceptions import ItemNotConfiguredError, ItemNotUsableError
from gameplay.models import InventoryItem, ItemTemplate, JailPrisoner, Manor
from gameplay.services.equipment_affixes import roll_equipment_reward_items_locked
from guests.constants import GENIE_TEMPLATE_KEY, JINTONG_TEMPLATE_KEY, YUNV_TEMPLATE_KEY
from guests.services.template_identity import get_owned_non_repeatable_template_ids

from .core import add_items_to_inventory_locked
from .payload_validation import ItemUseContext

ALADDIN_WISH_LAMP_ACTION = "aladdin_wish_lamp"
ALADDIN_MAGIC_LAMP_KEY = "aladdin_magic_lamp"
GENIE_CARD_KEY = "genie_guest_card"
JINTONG_CARD_KEY = "jintong_guest_card"
YUNV_CARD_KEY = "yunv_guest_card"

GENIE_ENCOUNTER_MIN_PRIOR_WISHES = 20
GENIE_ENCOUNTER_CHANCE = 0.05

# 牧场特产与金条从神灯产出时固定非绑定，避免绑定神灯开出后因商铺1折回收或不可拍卖导致收益大幅贬值。
LIVESTOCK_UNBOUND_KEYS = frozenset({"ji", "ya", "niu"})
ALWAYS_UNBOUND_REWARD_KEYS = LIVESTOCK_UNBOUND_KEYS | frozenset({"gold_bar"})
BOUND_GUEST_CARD_KEYS = frozenset({GENIE_CARD_KEY, JINTONG_CARD_KEY, YUNV_CARD_KEY})


@dataclass(frozen=True)
class WishOptionMeta:
    key: str
    title: str


WISH_OPTION_SPECS: tuple[WishOptionMeta, ...] = (
    WishOptionMeta(key="recruit", title="给我找些好帮手"),
    WishOptionMeta(key="wealth", title="让我庄园进些财"),
    WishOptionMeta(key="growth", title="帮门客长些本事"),
    WishOptionMeta(key="equipment", title="赏件趁手的家伙"),
)

VALID_WISH_OPTION_KEYS = frozenset(spec.key for spec in WISH_OPTION_SPECS)

# ---------- 不同使用次数的递进对话 ----------

OPENING_DIALOGUE_FIRST = (
    "青烟慢悠悠散开，灯口探出个抱着胳膊的身影，打了个长长的哈欠。"
    "「这一觉睡得倒沉……外头如今是什么年景了？罢了，既是你能把灯擦亮，按规矩，说个心愿吧。」"
)

OPENING_DIALOGUES_EARLY: tuple[str, ...] = (
    "「怎么又是你？我这回才刚闭上眼。行吧，老规矩，挑一样说说。」",
    "「壶壁还热着呢。你们中原庄园主都这么勤快，一天到晚有许不完的愿？」",
    "「先说好，一盏灯只顶一件事，别想着拿一个心愿套出两样来。讲吧。」",
)

OPENING_DIALOGUES_FAMILIAR: tuple[str, ...] = (
    "「轻点擦，这铜壶叫你盘得都快反光了。今天想要什么，银子、家伙，还是给手底下人添点进益？」",
    "「得，听见这动静我就知道是你。省点客套话，直接选吧，办完我好继续躺着。」",
    "「隔三差五就把我晃醒，倒比当年西域那几个商队还会使唤人。说说，这回缺什么？」",
)

OPENING_DIALOGUES_LOOSENING: tuple[str, ...] = (
    "「我算看明白了，落在你手里，这觉是别想安生睡了。趁我现在还没彻底醒透，快挑吧。」",
    "「刚缩回壶里没多会儿，外头又响了。这旧铜壶，倒比集市上的茶馆还热闹。」",
    "「前阵子路过你庄园后厨，炖肉的香味飘得老远……罢了，先说今天想要什么吧。」",
)

OPENING_DIALOGUE_TWENTIETH = (
    "铜灯还没搓热，灯神自己先飘了出来，盘腿坐到了灯嘴上。"
    "「叫你折腾这么些回，这觉是彻底睡不成了。罢了，壶里也闷得慌，出来透透气倒也不赖。今天想许什么，说吧。」"
)

OPENING_DIALOGUES_AWAKENED: tuple[str, ...] = (
    "「今天倒来得早。前几回顺道瞧了眼你庄园的院子，打理得还算齐整……咳，先说正事吧，要哪一样？」",
    "「别光顾着搓灯了。外头刚泡的新茶闻着怪香的，待会儿办完事，我再多待片刻。」",
    "「说起来，你聚贤庄里那些门客平时都爱聊些什么？算了，先挑今天的心愿吧。」",
)

OPENING_DIALOGUES_OWNED: tuple[str, ...] = (
    "「人都在你聚贤庄喝茶了，怎么还拿壶晃我？说吧，今儿又惦记着什么？」",
    "「刚在院里晒了会儿太阳，袖口就冒烟了。挑吧，自家人好商量。」",
    "「灯里藏的那点家底迟早被你掏空。要哪样，自己点吧。」",
)

GENIE_ENCOUNTER_DIALOGUE = (
    "心愿刚落停，青烟这回却没有缩回灯口。灯神把旧铜壶随手往腰间一别，拍了拍袖子上的尘土，环顾了眼院子。"
    "「壶里待久了怪冷清的，你这儿倒热闹。腾间清静屋子出来吧——闲事我不管，真要动起手来，前三回我替你应付。」"
)

DUPLICATE_COMPANION_FALLBACK_TEXT = "那小家伙早就在你院里干得起劲了，换根金条抵给你吧。"

# ---------- 愿望 4 装备池（全部复用现有非商铺装备，自动走 70% 随机词缀）----------

GREEN_EQUIPMENT_POOL: tuple[str, ...] = (
    "equip_suozijia",
    "equip_xuantiejia",
    "equip_shanwenjia",
    "equip_huwenkui",
    "equip_baoutoukui",
    "equip_yanlingmao",
    "equip_jifengxue",
    "equip_tayunxue",
    "equip_yemantoukie",
    "equip_yemankandao",
    "equip_nichangyuyi",
    "equip_nichangwuxie",
)

BLUE_EQUIPMENT_POOL: tuple[str, ...] = (
    "equip_xuantiekui",
    "equip_hantiekui",
    "equip_wujinjia",
    "equip_linwenzhanjia",
    "equip_lingboxie",
    "equip_zhuifengxue",
    "equip_xiaoweichangjian",
    "equip_xiaoweikaijia",
    "equip_qinglongkui",
    "equip_qinglongjia",
    "equip_nohara_pan",
    "equip_action_mask",
)

BLUE_EASTER_EGG_EQUIPMENT_KEYS = frozenset({"equip_nohara_pan", "equip_action_mask"})

PURPLE_EQUIPMENT_POOL: tuple[str, ...] = (
    "equip_tiancanbaoyi",
    "equip_pojunzhanjia",
    "equip_tianjidaopao",
    "equip_bawangkui",
    "equip_pojunkui",
    "equip_zijinhulu",
    "equip_xuanmingdeng",
    "equip_hunyuansan",
    "equip_tulongdao",
    "equip_yuxiao",
    "equip_jinshejian",
    "equip_yuanyangdao",
    "equip_libiegou",
    "equip_biyudao",
    "equip_zhurixue",
)

ORANGE_HEADLINER_EQUIPMENT_KEY = "equip_jinsirujia"

# ---------- 四大愿望权重表（总权重统一为 1000，精确到 0.1%）----------

RECRUIT_WISH_OUTCOMES: tuple[dict[str, Any], ...] = (
    {
        "key": "fangdajing",
        "weight": 380,
        "item_key": "fangdajing",
        "min_qty": 15,
        "max_qty": 25,
        "story": "挑人得先看清成色，这些放大镜你留着慢慢照。",
    },
    {
        "key": "recruitment_card",
        "weight": 320,
        "item_key": "recruitment_card",
        "min_qty": 4,
        "max_qty": 6,
        "story": "聚贤庄多排几场试炼总没错，招募卡给你备好了。",
    },
    {
        "key": "recruitment_speedup_card",
        "weight": 220,
        "item_key": "recruitment_speedup_card",
        "min_qty": 2,
        "max_qty": 3,
        "story": "看你等得心急，拿去催一催聚贤庄吧。",
    },
    {
        "key": "recruit_bundle",
        "weight": 80,
        "bundle": {"recruitment_card": 4, "recruitment_speedup_card": 2, "fangdajing": 10},
        "story": "难得今天心情不错，招贤用得上的几样一并给你凑齐了。",
    },
)

WEALTH_WISH_OUTCOMES: tuple[dict[str, Any], ...] = (
    {
        "key": "ji",
        "weight": 250,
        "item_key": "ji",
        "min_qty": 2500,
        "max_qty": 3500,
        "story": "门外怎么这么吵？哦，给你赶了群土鸡进院，拉去商铺也算一笔进账。",
    },
    {
        "key": "ya",
        "weight": 250,
        "item_key": "ya",
        "min_qty": 2000,
        "max_qty": 3000,
        "story": "池塘边放了批肥鸭，养着太闹腾，转手换银子正合适。",
    },
    {
        "key": "niu",
        "weight": 240,
        "item_key": "niu",
        "min_qty": 400,
        "max_qty": 600,
        "story": "几百头大青牛停在庄外了，好生点点数，卖出去够宽裕好一阵。",
    },
    {
        "key": "gold_bar_single",
        "weight": 160,
        "item_key": "gold_bar",
        "min_qty": 1,
        "max_qty": 1,
        "story": "要见现钱是不是？一根金条放桌上了，拿稳。",
    },
    {
        "key": "gold_bar_double",
        "weight": 20,
        "item_key": "gold_bar",
        "min_qty": 2,
        "max_qty": 2,
        "story": "今天倒赶巧，从箱底摸出来两根，一并给你了。",
    },
    {
        "key": "jintong",
        "weight": 40,
        "item_key": JINTONG_CARD_KEY,
        "guest_template_key": JINTONG_TEMPLATE_KEY,
        "fallback_item_key": "gold_bar",
        "min_qty": 1,
        "max_qty": 1,
        "story": ("灯口先滚出一块大金砖，后头跟着个红衣小童。" "他拍拍土站起身，说往后庄园里的打工活计，算他一份。"),
    },
    {
        "key": "yunv",
        "weight": 40,
        "item_key": YUNV_CARD_KEY,
        "guest_template_key": YUNV_TEMPLATE_KEY,
        "fallback_item_key": "gold_bar",
        "min_qty": 1,
        "max_qty": 1,
        "story": (
            "一枝翡翠摇钱枝先探了出来，玉女笑盈盈跨出青烟，" "说最爱替人收拾零碎宝箱，往后跟着庄园主干活准不亏。"
        ),
    },
)

GROWTH_WISH_OUTCOMES: tuple[dict[str, Any], ...] = (
    {
        "key": "experience_peach",
        "weight": 350,
        "item_key": "experience_peach",
        "min_qty": 4,
        "max_qty": 6,
        "story": "带了几只仙桃，给练功的门客垫垫肚子，能省下不少工夫。",
    },
    {
        "key": "experience_pineapple",
        "weight": 300,
        "item_key": "experience_pineapple",
        "min_qty": 3,
        "max_qty": 5,
        "story": "西域带回来的大菠萝，甜中带酸，门客吃了倒挺提神。",
    },
    {
        "key": "experience_watermelon",
        "weight": 200,
        "item_key": "experience_watermelon",
        "min_qty": 2,
        "max_qty": 3,
        "story": "练功最耗心神，这几个冰西瓜留给门客慢慢消化。",
    },
    {
        "key": "xisuidan",
        "weight": 150,
        "item_key": "xisuidan",
        "min_qty": 1,
        "max_qty": 1,
        "story": "从壶底翻出颗洗髓丹，平时舍不得拿的，今天归你了。",
    },
)

EQUIPMENT_WISH_TIERS: tuple[dict[str, Any], ...] = (
    {
        "key": "green_equip",
        "weight": 460,
        "pool": GREEN_EQUIPMENT_POOL,
        "story": "灯腹深处积了些旧行头，擦干净还能凑合披挂。",
    },
    {
        "key": "blue_equip",
        "weight": 370,
        "pool": BLUE_EQUIPMENT_POOL,
        "story": "挑了件挺耐用的蓝装，比寻常铺子里的货色扎实些。",
        "easter_egg_keys": BLUE_EASTER_EGG_EQUIPMENT_KEYS,
        "easter_egg_story": "里头太暗随手摸出来的，瞧着古怪，拎手里倒意外地趁手。",
    },
    {
        "key": "purple_equip",
        "weight": 155,
        "pool": PURPLE_EQUIPMENT_POOL,
        "story": "这件可是正经压箱底的好货，拿去配给你最看重的门客吧。",
    },
    {
        "key": "orange_jinsirujia",
        "weight": 15,
        "pool": (ORANGE_HEADLINER_EQUIPMENT_KEY,),
        "story": (
            "青烟散尽，一件织满细金丝的软甲落在了案头。"
            "灯神瞥了一眼，轻声道：「波斯工坊早年留下的物件，如今倒是落你手里了。」"
        ),
    },
)


def resolve_lamp_opening_dialogue(prior_wish_count: int, *, has_genie: bool) -> str:
    """根据庄园累计许愿次数与灯神是否已入庄，返回即将开启这一次擦灯的开场对话。"""
    count = max(0, int(prior_wish_count or 0))
    if has_genie:
        return OPENING_DIALOGUES_OWNED[count % len(OPENING_DIALOGUES_OWNED)]

    next_use = count + 1
    if next_use == 1:
        return OPENING_DIALOGUE_FIRST
    if next_use <= 5:
        return OPENING_DIALOGUES_EARLY[(next_use - 2) % len(OPENING_DIALOGUES_EARLY)]
    if next_use <= 12:
        return OPENING_DIALOGUES_FAMILIAR[(next_use - 6) % len(OPENING_DIALOGUES_FAMILIAR)]
    if next_use <= 19:
        return OPENING_DIALOGUES_LOOSENING[(next_use - 13) % len(OPENING_DIALOGUES_LOOSENING)]
    if next_use == 20:
        return OPENING_DIALOGUE_TWENTIETH
    return OPENING_DIALOGUES_AWAKENED[(next_use - 21) % len(OPENING_DIALOGUES_AWAKENED)]


def manor_has_aladdin_guest(manor: Manor, *, template_key: str, card_key: str) -> bool:
    """检查庄园是否已持有指定神灯隐藏门客（在庄、升阶同源、持卡或被俘未归均算持有）。"""
    if manor.guests.filter(template__key=template_key).exists():
        return True
    if InventoryItem.objects.filter(manor=manor, template__key=card_key, quantity__gt=0).exists():
        return True
    if JailPrisoner.objects.filter(
        original_manor=manor,
        guest_template__key=template_key,
        status__in=(JailPrisoner.Status.HELD, JailPrisoner.Status.PENDING_RETURN),
    ).exists():
        return True
    from guests.models import GuestTemplate

    template_id = GuestTemplate.objects.filter(key=template_key).values_list("id", flat=True).first()
    if template_id is not None and template_id in get_owned_non_repeatable_template_ids(manor.id):
        return True
    return False


def build_aladdin_lamp_modal_config(manor: Manor) -> dict[str, Any]:
    """构建仓库神灯许愿弹窗数据（仅含递进对话与四个心愿选项，不展示具体次数和奖池明细说明）。"""
    has_genie = manor_has_aladdin_guest(manor, template_key=GENIE_TEMPLATE_KEY, card_key=GENIE_CARD_KEY)
    dialogue = resolve_lamp_opening_dialogue(int(manor.aladdin_lamp_wish_count or 0), has_genie=has_genie)
    return {
        "dialogue": dialogue,
        "options": [
            {
                "key": spec.key,
                "title": spec.title,
            }
            for spec in WISH_OPTION_SPECS
        ],
    }


def _resolve_item_templates(item_keys: set[str]) -> dict[str, ItemTemplate]:
    templates = {tpl.key: tpl for tpl in ItemTemplate.objects.filter(key__in=item_keys)}
    missing = sorted(item_keys - set(templates))
    if missing:
        raise ItemNotConfiguredError(f"阿拉丁神灯奖励模板缺失：{', '.join(missing)}")
    return templates


def _grant_lamp_rewards_locked(
    manor: Manor,
    raw_items: dict[str, int],
    *,
    source_is_bound: bool,
    rng: Any,
    roll_equipment_affixes: bool = False,
) -> tuple[dict[str, int], dict[str, ItemTemplate]]:
    """按绑定规则发放神灯奖励，并返回实际入库物品及模板映射。"""
    base_templates = _resolve_item_templates(set(raw_items))
    if roll_equipment_affixes:
        actual_items, actual_templates = roll_equipment_reward_items_locked(
            raw_items,
            templates=base_templates,
            rng=rng,
        )
    else:
        actual_items = dict(raw_items)
        actual_templates = base_templates

    bound_batch: dict[str, int] = {}
    unbound_batch: dict[str, int] = {}
    for key, qty in actual_items.items():
        if qty <= 0:
            continue
        if key in ALWAYS_UNBOUND_REWARD_KEYS:
            unbound_batch[key] = unbound_batch.get(key, 0) + qty
        elif key in BOUND_GUEST_CARD_KEYS:
            bound_batch[key] = bound_batch.get(key, 0) + qty
        elif source_is_bound:
            bound_batch[key] = bound_batch.get(key, 0) + qty
        else:
            unbound_batch[key] = unbound_batch.get(key, 0) + qty

    if bound_batch:
        add_items_to_inventory_locked(manor, bound_batch, templates=actual_templates, is_bound=True)
    if unbound_batch:
        add_items_to_inventory_locked(manor, unbound_batch, templates=actual_templates, is_bound=False)
    return actual_items, actual_templates


def _roll_standard_wish(
    manor: Manor,
    outcomes: tuple[dict[str, Any], ...],
    *,
    rng: Any,
) -> tuple[dict[str, int], str]:
    weights = [int(entry["weight"]) for entry in outcomes]
    chosen = weighted_random_choice(list(outcomes), weights, rng)
    story = str(chosen["story"])

    if "bundle" in chosen:
        return {str(key): int(qty) for key, qty in chosen["bundle"].items()}, story

    item_key = str(chosen["item_key"])
    guest_template_key = chosen.get("guest_template_key")
    if guest_template_key and manor_has_aladdin_guest(manor, template_key=str(guest_template_key), card_key=item_key):
        fallback_key = str(chosen["fallback_item_key"])
        return {fallback_key: 1}, DUPLICATE_COMPANION_FALLBACK_TEXT

    min_qty = int(chosen["min_qty"])
    max_qty = int(chosen["max_qty"])
    qty = min_qty if min_qty == max_qty else rng.randint(min_qty, max_qty)
    return {item_key: qty}, story


def _roll_equipment_wish(*, rng: Any) -> tuple[dict[str, int], str]:
    weights = [int(entry["weight"]) for entry in EQUIPMENT_WISH_TIERS]
    tier = weighted_random_choice(list(EQUIPMENT_WISH_TIERS), weights, rng)
    pool = tier["pool"]
    chosen_key = pool[0] if len(pool) == 1 else rng.choice(pool)
    easter_egg_keys = tier.get("easter_egg_keys") or ()
    if chosen_key in easter_egg_keys and tier.get("easter_egg_story"):
        story = str(tier["easter_egg_story"])
    else:
        story = str(tier["story"])
    return {str(chosen_key): 1}, story


def _format_reward_summary(items: dict[str, int], templates: dict[str, ItemTemplate]) -> str:
    return "、".join(f"{templates[key].name} ×{qty}" for key, qty in items.items() if qty > 0)


def apply_aladdin_wish_lamp(
    item: InventoryItem,
    *,
    context: ItemUseContext,
    rng: Any,
) -> dict[str, Any]:
    """使用阿拉丁神灯：校验愿望选项、累加次数、发放愿望奖励并在满20次后独立判定灯神奇遇。"""
    wish_option = str(context.selected_wish_option or "").strip()
    if wish_option not in VALID_WISH_OPTION_KEYS:
        raise ItemNotUsableError(item.template.name, message="请先选择一个心愿")

    manor = item.manor
    prior_wish_count = int(manor.aladdin_lamp_wish_count or 0)
    new_wish_count = prior_wish_count + 1

    if wish_option == "recruit":
        raw_items, story = _roll_standard_wish(manor, RECRUIT_WISH_OUTCOMES, rng=rng)
        roll_affixes = False
    elif wish_option == "wealth":
        raw_items, story = _roll_standard_wish(manor, WEALTH_WISH_OUTCOMES, rng=rng)
        roll_affixes = False
    elif wish_option == "growth":
        raw_items, story = _roll_standard_wish(manor, GROWTH_WISH_OUTCOMES, rng=rng)
        roll_affixes = False
    else:
        raw_items, story = _roll_equipment_wish(rng=rng)
        roll_affixes = True

    actual_items, actual_templates = _grant_lamp_rewards_locked(
        manor,
        raw_items,
        source_is_bound=context.source_is_bound,
        rng=rng,
        roll_equipment_affixes=roll_affixes,
    )

    manor.aladdin_lamp_wish_count = new_wish_count
    manor.save(update_fields=["aladdin_lamp_wish_count"])

    genie_triggered = False
    genie_items: dict[str, int] = {}
    genie_templates: dict[str, ItemTemplate] = {}
    if (
        prior_wish_count >= GENIE_ENCOUNTER_MIN_PRIOR_WISHES
        and not manor_has_aladdin_guest(manor, template_key=GENIE_TEMPLATE_KEY, card_key=GENIE_CARD_KEY)
        and rng.random() < GENIE_ENCOUNTER_CHANCE
    ):
        genie_items, genie_templates = _grant_lamp_rewards_locked(
            manor,
            {GENIE_CARD_KEY: 1},
            source_is_bound=True,
            rng=rng,
            roll_equipment_affixes=False,
        )
        genie_triggered = True

    reward_text = _format_reward_summary(actual_items, actual_templates)
    wish_message = f"{story}\n\n获得：{reward_text}"
    full_message = wish_message
    extra_messages: list[dict[str, str]] = []
    if genie_triggered:
        genie_text = _format_reward_summary(genie_items, genie_templates)
        genie_message = f"{GENIE_ENCOUNTER_DIALOGUE}\n\n额外获得：{genie_text}"
        full_message = f"{wish_message}\n\n【奇遇 · 灯神现身】\n{genie_message}"
        extra_messages.append(
            {
                "title": "奇遇 · 灯神现身",
                "message": genie_message,
            }
        )

    combined_items = dict(actual_items)
    for key, qty in genie_items.items():
        combined_items[key] = combined_items.get(key, 0) + qty

    result: dict[str, Any] = {
        "wish_option": wish_option,
        "wish_count": new_wish_count,
        "items": combined_items,
        "genie_triggered": genie_triggered,
        "_message": full_message,
    }
    if extra_messages:
        result["_primary_message"] = wish_message
        result["_extra_messages"] = extra_messages
    return result
