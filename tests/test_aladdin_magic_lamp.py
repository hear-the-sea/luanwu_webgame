"""阿拉丁神灯、隐藏门客（灯神/金童/玉女）、打工专属被动与三愿奇术综合测试。"""

from __future__ import annotations

import random
from datetime import timedelta
from importlib import import_module
from pathlib import Path
from types import SimpleNamespace

import pytest
from django.apps import apps
from django.db import connection
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from battle.combatants_pkg.core import Combatant
from battle.random_context import CURRENT_BATTLE_ENGINE_VERSION
from battle.simulation.attack_execution import perform_attack
from battle.skills import trigger_skills
from core.exceptions import GuestError, ItemNotUsableError
from core.utils.yaml_validators import validate_all_configs
from gameplay.models import InventoryItem, ItemTemplate, JailPrisoner, WorkAssignment, WorkTemplate
from gameplay.services import luanwu_shop
from gameplay.services import work as work_service
from gameplay.services.inventory import aladdin_lamp
from gameplay.services.inventory import use as inventory_use
from gameplay.services.manor.core import ensure_manor
from guests.constants import (
    GENIE_TEMPLATE_KEY,
    GENIE_THREE_WISHES_SKILL_KEY,
    JINTONG_TEMPLATE_KEY,
    JINTONG_WORK_SILVER_SKILL_KEY,
    YUNV_TEMPLATE_KEY,
    YUNV_WORK_CHEST_SKILL_KEY,
)
from guests.models import Guest, GuestSkill, GuestStatus, GuestTemplate, Skill
from guests.services.recruitment_guests import create_guest_from_template
from guests.services.skills import forget_guest_skill, is_unforgettable_skill

ROOT = Path(__file__).resolve().parents[1]
migration_0366 = import_module("gameplay.migrations.0366_aladdin_magic_lamp")


def _apply_aladdin_migration() -> None:
    migration_0366.apply_aladdin_magic_lamp_content(apps, SimpleNamespace(connection=connection))


class _ScriptedRng:
    def __init__(self, *, randoms: list[float] | None = None, randints: list[int] | None = None):
        self._randoms = list(randoms or [0.0])
        self._randints = list(randints or [])
        self._r_idx = 0
        self._i_idx = 0

    def random(self) -> float:
        value = self._randoms[min(self._r_idx, len(self._randoms) - 1)]
        self._r_idx += 1
        return value

    def randint(self, a: int, b: int) -> int:
        if self._i_idx < len(self._randints):
            val = self._randints[self._i_idx]
            self._i_idx += 1
            return max(a, min(b, val))
        return a

    def choice(self, seq):
        return seq[0]

    def uniform(self, a: float, b: float) -> float:
        return a + (b - a) * self.random()

    def shuffle(self, seq) -> None:
        return None

    @staticmethod
    def Random():
        return random.Random(42)


def _ensure_item_template(
    key: str,
    name: str,
    *,
    effect_type: str = ItemTemplate.EffectType.RESOURCE,
    rarity: str = "blue",
    tradeable: bool = True,
    default_bound: bool = False,
    is_usable: bool = False,
    price: int = 1000,
    effect_payload: dict | None = None,
) -> ItemTemplate:
    tpl, _ = ItemTemplate.objects.update_or_create(
        key=key,
        defaults={
            "name": name,
            "effect_type": effect_type,
            "rarity": rarity,
            "tradeable": tradeable,
            "default_bound": default_bound,
            "is_usable": is_usable,
            "price": price,
            "effect_payload": effect_payload or {},
        },
    )
    return tpl


def _seed_lamp_pool_templates() -> None:
    _ensure_item_template("chunqiu_coin", "春秋币", effect_type=ItemTemplate.EffectType.RESOURCE)
    _ensure_item_template("fangdajing", "放大镜", effect_type=ItemTemplate.EffectType.TOOL, rarity="green")
    _ensure_item_template("recruitment_card", "招募卡", effect_type=ItemTemplate.EffectType.TOOL)
    _ensure_item_template("recruitment_speedup_card", "招募加速卡", effect_type=ItemTemplate.EffectType.TOOL)
    _ensure_item_template("ji", "鸡", rarity="black", price=100)
    _ensure_item_template("ya", "鸭", rarity="black", price=200)
    _ensure_item_template("niu", "牛", rarity="green", price=1500)
    _ensure_item_template("gold_bar", "金条", rarity="green", price=800000)
    _ensure_item_template(
        "experience_peach", "经验桃子", effect_type=ItemTemplate.EffectType.EXPERIENCE_ITEM, rarity="green"
    )
    _ensure_item_template("experience_pineapple", "经验菠萝", effect_type=ItemTemplate.EffectType.EXPERIENCE_ITEM)
    _ensure_item_template(
        "experience_watermelon", "经验西瓜", effect_type=ItemTemplate.EffectType.EXPERIENCE_ITEM, rarity="purple"
    )
    _ensure_item_template("xisuidan", "洗髓丹", effect_type=ItemTemplate.EffectType.TOOL, rarity="orange")
    _ensure_item_template(
        "equip_jinsirujia",
        "金丝软甲",
        effect_type="equip_armor",
        rarity="orange",
        effect_payload={"hp": 460, "defense": 22, "agility": 17, "luck": 24, "required_level": 70},
    )
    for key in aladdin_lamp.GREEN_EQUIPMENT_POOL:
        _ensure_item_template(
            key,
            f"绿装_{key}",
            effect_type="equip_armor",
            rarity="green",
            effect_payload={"defense": 10, "hp": 100, "required_level": 15},
        )
    for key in aladdin_lamp.BLUE_EQUIPMENT_POOL:
        _ensure_item_template(
            key,
            "野原家的平底锅" if key == "equip_nohara_pan" else f"蓝装_{key}",
            effect_type="equip_weapon",
            rarity="blue",
            effect_payload={"force": 20, "agility": 10, "required_level": 30},
        )
    for key in aladdin_lamp.PURPLE_EQUIPMENT_POOL:
        _ensure_item_template(
            key,
            f"紫装_{key}",
            effect_type="equip_weapon",
            rarity="purple",
            effect_payload={"force": 40, "defense": 15, "required_level": 50},
        )


def test_aladdin_yaml_configs_validate_cleanly():
    result = validate_all_configs(ROOT / "data")
    assert result.errors == []


def test_aladdin_lamp_dialogue_evolves_across_usage_stages():
    first = aladdin_lamp.resolve_lamp_opening_dialogue(0, has_genie=False)
    second = aladdin_lamp.resolve_lamp_opening_dialogue(1, has_genie=False)
    third = aladdin_lamp.resolve_lamp_opening_dialogue(2, has_genie=False)
    sixth = aladdin_lamp.resolve_lamp_opening_dialogue(5, has_genie=False)
    thirteenth = aladdin_lamp.resolve_lamp_opening_dialogue(12, has_genie=False)
    twentieth = aladdin_lamp.resolve_lamp_opening_dialogue(19, has_genie=False)
    twenty_first = aladdin_lamp.resolve_lamp_opening_dialogue(20, has_genie=False)
    owned = aladdin_lamp.resolve_lamp_opening_dialogue(25, has_genie=True)

    assert first == aladdin_lamp.OPENING_DIALOGUE_FIRST
    assert second in aladdin_lamp.OPENING_DIALOGUES_EARLY
    assert third in aladdin_lamp.OPENING_DIALOGUES_EARLY
    assert second != third
    assert sixth in aladdin_lamp.OPENING_DIALOGUES_FAMILIAR
    assert thirteenth in aladdin_lamp.OPENING_DIALOGUES_LOOSENING
    assert twentieth == aladdin_lamp.OPENING_DIALOGUE_TWENTIETH
    assert twenty_first in aladdin_lamp.OPENING_DIALOGUES_AWAKENED
    assert owned in aladdin_lamp.OPENING_DIALOGUES_OWNED
    # 不显式剧透具体数字或“收服/搬去住”直白提示
    for line in (twentieth, *aladdin_lamp.OPENING_DIALOGUES_AWAKENED):
        assert "20" not in line
        assert "5%" not in line
        assert "收服" not in line


@pytest.mark.django_db
def test_migration_0366_syncs_aladdin_content_idempotently():
    _apply_aladdin_migration()
    _apply_aladdin_migration()

    lamp = ItemTemplate.objects.get(key="aladdin_magic_lamp")
    assert lamp.name == "阿拉丁神灯"
    assert lamp.rarity == "purple"
    assert lamp.is_usable is True
    assert lamp.effect_payload == {"action": "aladdin_wish_lamp"}
    assert bool(lamp.image)

    for card_key in ("genie_guest_card", "jintong_guest_card", "yunv_guest_card"):
        card = ItemTemplate.objects.get(key=card_key)
        assert card.default_bound is True
        assert card.tradeable is False

    genie_tpl = GuestTemplate.objects.get(key=GENIE_TEMPLATE_KEY)
    assert genie_tpl.rarity == "purple"
    assert genie_tpl.archetype == "military"
    assert genie_tpl.recruitable is False
    assert genie_tpl.attribute_weights == {"force": 35, "intellect": 8, "defense": 22, "agility": 35}
    assert bool(genie_tpl.avatar)
    assert list(genie_tpl.initial_skills.values_list("key", flat=True)) == [GENIE_THREE_WISHES_SKILL_KEY]

    jintong_tpl = GuestTemplate.objects.get(key=JINTONG_TEMPLATE_KEY)
    assert jintong_tpl.rarity == "green"
    assert jintong_tpl.archetype == "military"
    assert list(jintong_tpl.initial_skills.values_list("key", flat=True)) == [JINTONG_WORK_SILVER_SKILL_KEY]

    yunv_tpl = GuestTemplate.objects.get(key=YUNV_TEMPLATE_KEY)
    assert yunv_tpl.rarity == "green"
    assert yunv_tpl.archetype == "civil"
    assert list(yunv_tpl.initial_skills.values_list("key", flat=True)) == [YUNV_WORK_CHEST_SKILL_KEY]


@pytest.mark.django_db
def test_purchase_aladdin_lamp_from_luanwu_shop_costs_3_coins(django_user_model):
    _apply_aladdin_migration()
    user = django_user_model.objects.create_user(username="lamp_shop_buyer", password="pass123")
    manor = ensure_manor(user)
    coin = _ensure_item_template("chunqiu_coin", "春秋币")
    InventoryItem.objects.create(manor=manor, template=coin, quantity=6, bound_quantity=3)

    res = luanwu_shop.purchase_luanwu_shop_item(manor, "aladdin_magic_lamp", quantity=2, allow_bound=True)
    assert res["total_cost"] == 6
    assert res["granted_items"] == {"aladdin_magic_lamp": 2}
    assert res["daily_limit"] == 3
    assert res["daily_purchased"] == 2
    assert res["daily_remaining"] == 1
    lamp_inv = InventoryItem.objects.get(manor=manor, template__key="aladdin_magic_lamp")
    assert lamp_inv.quantity == 2
    assert lamp_inv.bound_quantity == 1
    assert lamp_inv.unbound_quantity == 1


@pytest.mark.django_db
def test_aladdin_lamp_luanwu_shop_daily_limit_of_3_and_next_day_reset(django_user_model, monkeypatch):
    from datetime import date

    from core.exceptions import GameError

    _apply_aladdin_migration()
    user = django_user_model.objects.create_user(username="lamp_daily_limit", password="pass123")
    manor = ensure_manor(user)
    coin = _ensure_item_template("chunqiu_coin", "春秋币")
    InventoryItem.objects.create(manor=manor, template=coin, quantity=30)

    day_one = date(2026, 12, 14)
    day_two = date(2026, 12, 15)
    monkeypatch.setattr(luanwu_shop.timezone, "localdate", lambda: day_one)

    # 1) 初始上下文：每日限购 3，已购 0，可买上限 3
    ctx0 = luanwu_shop.build_luanwu_shop_context(manor)
    lamp_card0 = next(p for p in ctx0["luanwu_shop_products"] if p["key"] == "aladdin_magic_lamp")
    assert lamp_card0["daily_limit"] == 3
    assert lamp_card0["daily_purchased"] == 0
    assert lamp_card0["daily_remaining"] == 3
    assert lamp_card0["max_quantity"] == 3
    assert lamp_card0["can_purchase"] is True

    # 2) 单次买 4 个被拒且不扣春秋币
    with pytest.raises(GameError, match="今日最多还可兑换 3 个"):
        luanwu_shop.purchase_luanwu_shop_item(manor, "aladdin_magic_lamp", quantity=4)
    assert InventoryItem.objects.get(manor=manor, template=coin).quantity == 30

    # 3) 当日累计买 1 + 2 = 3 个成功
    r1 = luanwu_shop.purchase_luanwu_shop_item(manor, "aladdin_magic_lamp", quantity=1)
    assert r1["daily_purchased"] == 1
    assert r1["daily_remaining"] == 2

    with pytest.raises(GameError, match="今日最多还可兑换 2 个"):
        luanwu_shop.purchase_luanwu_shop_item(manor, "aladdin_magic_lamp", quantity=3)
    assert InventoryItem.objects.get(manor=manor, template=coin).quantity == 27

    r2 = luanwu_shop.purchase_luanwu_shop_item(manor, "aladdin_magic_lamp", quantity=2)
    assert r2["daily_purchased"] == 3
    assert r2["daily_remaining"] == 0
    assert InventoryItem.objects.get(manor=manor, template=coin).quantity == 21
    assert InventoryItem.objects.get(manor=manor, template__key="aladdin_magic_lamp").quantity == 3

    # 4) 买满 3 个后再次购买被拒，且不扣春秋币
    with pytest.raises(GameError, match="今日已达兑换上限"):
        luanwu_shop.purchase_luanwu_shop_item(manor, "aladdin_magic_lamp", quantity=1)
    assert InventoryItem.objects.get(manor=manor, template=coin).quantity == 21

    # 5) 商城页面渲染显示已达限购且禁止购买
    browser = Client()
    assert browser.login(username="lamp_daily_limit", password="pass123")
    page = browser.get(reverse("gameplay:luanwu_shop"))
    assert page.status_code == 200
    html = page.content.decode()
    assert "今日限购 3/3" in html
    assert "今日已达限购（3/3）" in html
    lamp_card_done = next(p for p in page.context["luanwu_shop_products"] if p["key"] == "aladdin_magic_lamp")
    assert lamp_card_done["can_purchase"] is False
    assert lamp_card_done["max_quantity"] == 0

    # 6) 跨自然日后额度自动重置，可再次购买
    monkeypatch.setattr(luanwu_shop.timezone, "localdate", lambda: day_two)
    r3 = luanwu_shop.purchase_luanwu_shop_item(manor, "aladdin_magic_lamp", quantity=3)
    assert r3["daily_purchased"] == 3
    assert r3["daily_remaining"] == 0
    assert InventoryItem.objects.get(manor=manor, template__key="aladdin_magic_lamp").quantity == 6


@pytest.mark.django_db
def test_aladdin_lamp_four_wishes_livestock_unbound_and_duplicate_companion_fallback(django_user_model, monkeypatch):
    _apply_aladdin_migration()
    user = django_user_model.objects.create_user(username="lamp_wishes", password="pass123")
    manor = ensure_manor(user)
    _seed_lamp_pool_templates()
    lamp_tpl = ItemTemplate.objects.get(key="aladdin_magic_lamp")
    lamp_item = InventoryItem.objects.create(manor=manor, template=lamp_tpl, quantity=10, bound_quantity=10)

    # 1) 未选心愿时报错且不消耗神灯
    with pytest.raises(ItemNotUsableError, match="请先选择一个心愿"):
        inventory_use.use_inventory_item(lamp_item, manor=manor, binding_mode="bound")
    lamp_item.refresh_from_db()
    assert lamp_item.quantity == 10

    # 2) 求贤愿：命中招贤组合礼包（weight 末尾 80，roll=0.95）
    monkeypatch.setattr(inventory_use, "inventory_random", _ScriptedRng(randoms=[0.95]))
    res_recruit = inventory_use.use_inventory_item(lamp_item, manor=manor, binding_mode="bound", wish_option="recruit")
    assert res_recruit["items"] == {"recruitment_card": 4, "recruitment_speedup_card": 2, "fangdajing": 10}
    assert InventoryItem.objects.get(manor=manor, template__key="recruitment_card").bound_quantity == 4

    # 3) 求财愿：绑定神灯开出大批土鸡，固定按非绑定入库且数量在 2500~3500
    monkeypatch.setattr(inventory_use, "inventory_random", _ScriptedRng(randoms=[0.05], randints=[3000]))
    res_chicken = inventory_use.use_inventory_item(lamp_item, manor=manor, binding_mode="bound", wish_option="wealth")
    assert res_chicken["items"] == {"ji": 3000}
    chicken_inv = InventoryItem.objects.get(manor=manor, template__key="ji")
    assert chicken_inv.quantity == 3000
    assert chicken_inv.bound_quantity == 0
    assert chicken_inv.unbound_quantity == 3000

    # 4) 求财愿：绑定神灯直接开出金条及重复命中金童折算金条均固定按非绑定入库
    # 权重累计：ji(250)+ya(250)+niu(240)=740 -> gold_bar_single 落在 [740, 900) => roll=0.80
    monkeypatch.setattr(inventory_use, "inventory_random", _ScriptedRng(randoms=[0.80]))
    res_gold = inventory_use.use_inventory_item(lamp_item, manor=manor, binding_mode="bound", wish_option="wealth")
    assert res_gold["items"] == {"gold_bar": 1}
    gold_inv = InventoryItem.objects.get(manor=manor, template__key="gold_bar")
    assert gold_inv.quantity == 1
    assert gold_inv.bound_quantity == 0
    assert gold_inv.unbound_quantity == 1

    # 权重累计：ji(250)+ya(250)+niu(240)+gold1(160)+gold2(20)=920 -> 金童落在 [920, 960) => roll=0.93
    monkeypatch.setattr(inventory_use, "inventory_random", _ScriptedRng(randoms=[0.93]))
    res_jintong = inventory_use.use_inventory_item(lamp_item, manor=manor, binding_mode="bound", wish_option="wealth")
    assert res_jintong["items"] == {"jintong_guest_card": 1}
    assert InventoryItem.objects.get(manor=manor, template__key="jintong_guest_card").bound_quantity == 1

    monkeypatch.setattr(inventory_use, "inventory_random", _ScriptedRng(randoms=[0.93]))
    res_dup = inventory_use.use_inventory_item(lamp_item, manor=manor, binding_mode="bound", wish_option="wealth")
    assert res_dup["items"] == {"gold_bar": 1}
    assert aladdin_lamp.DUPLICATE_COMPANION_FALLBACK_TEXT in res_dup["_message"]
    gold_inv.refresh_from_db()
    assert gold_inv.quantity == 2
    assert gold_inv.bound_quantity == 0
    assert gold_inv.unbound_quantity == 2

    # 5) 求道愿：命中洗髓丹（[850, 1000) => roll=0.90）
    monkeypatch.setattr(inventory_use, "inventory_random", _ScriptedRng(randoms=[0.90]))
    res_growth = inventory_use.use_inventory_item(lamp_item, manor=manor, binding_mode="bound", wish_option="growth")
    assert res_growth["items"] == {"xisuidan": 1}

    # 6) 求宝愿：命中橙色金丝软甲（[985, 1000) => roll=0.99；第2个随机0.99跳过词缀便于精确断言）
    monkeypatch.setattr(inventory_use, "inventory_random", _ScriptedRng(randoms=[0.99, 0.99]))
    res_equip = inventory_use.use_inventory_item(lamp_item, manor=manor, binding_mode="bound", wish_option="equipment")
    assert res_equip["items"] == {"equip_jinsirujia": 1}
    assert "波斯工坊" in res_equip["_message"]

    # 7) 求宝愿：命中蓝装彩蛋（野原家的平底锅）展示专属台词
    class _BluePanRng(_ScriptedRng):
        def choice(self, seq):
            return "equip_nohara_pan" if "equip_nohara_pan" in seq else seq[0]

    monkeypatch.setattr(inventory_use, "inventory_random", _BluePanRng(randoms=[0.55, 0.99]))
    res_pan = inventory_use.use_inventory_item(lamp_item, manor=manor, binding_mode="bound", wish_option="equipment")
    assert res_pan["items"] == {"equip_nohara_pan": 1}
    assert "瞧着古怪" in res_pan["_message"]


@pytest.mark.django_db
def test_genie_encounter_requires_20_prior_wishes_then_5_percent_and_stops_when_owned_or_held(
    django_user_model, monkeypatch
):
    _apply_aladdin_migration()
    user = django_user_model.objects.create_user(username="lamp_genie_enc", password="pass123")
    manor = ensure_manor(user)
    _seed_lamp_pool_templates()
    lamp_tpl = ItemTemplate.objects.get(key="aladdin_magic_lamp")
    lamp_item = InventoryItem.objects.create(manor=manor, template=lamp_tpl, quantity=10)

    # 第 20 次使用（prior=19）：即使随机数极小 (0.0) 也绝不触发灯神
    manor.aladdin_lamp_wish_count = 19
    manor.save(update_fields=["aladdin_lamp_wish_count"])
    monkeypatch.setattr(inventory_use, "inventory_random", _ScriptedRng(randoms=[0.0, 0.0]))
    res_20 = inventory_use.use_inventory_item(lamp_item, manor=manor, wish_option="growth")
    assert res_20["wish_count"] == 20
    assert res_20["genie_triggered"] is False
    assert not InventoryItem.objects.filter(manor=manor, template__key="genie_guest_card").exists()

    # 第 21 次使用（prior=20）：RNG = 0.06 >= 0.05 不触发
    monkeypatch.setattr(inventory_use, "inventory_random", _ScriptedRng(randoms=[0.0, 0.06]))
    res_21_miss = inventory_use.use_inventory_item(lamp_item, manor=manor, wish_option="growth")
    assert res_21_miss["wish_count"] == 21
    assert res_21_miss["genie_triggered"] is False

    # 第 22 次使用（prior=21）：RNG = 0.04 < 0.05 触发灯神门客卡
    monkeypatch.setattr(inventory_use, "inventory_random", _ScriptedRng(randoms=[0.0, 0.04]))
    res_22_hit = inventory_use.use_inventory_item(lamp_item, manor=manor, wish_option="growth")
    assert res_22_hit["wish_count"] == 22
    assert res_22_hit["genie_triggered"] is True
    assert res_22_hit["items"].get("genie_guest_card") == 1
    assert aladdin_lamp.GENIE_ENCOUNTER_DIALOGUE in res_22_hit["_message"]

    # 已有灯神门客卡后停止重复触发
    monkeypatch.setattr(inventory_use, "inventory_random", _ScriptedRng(randoms=[0.0, 0.01]))
    res_23_dup = inventory_use.use_inventory_item(lamp_item, manor=manor, wish_option="growth")
    assert res_23_dup["genie_triggered"] is False

    # 消耗门客卡招募灯神后，灯神在庄也不会再触发
    genie_card = InventoryItem.objects.get(manor=manor, template__key="genie_guest_card")
    summon_res = inventory_use.use_inventory_item(genie_card, manor=manor, binding_mode="bound")
    assert "灯神" in summon_res["_message"]
    genie = Guest.objects.get(manor=manor, template__key=GENIE_TEMPLATE_KEY)
    assert genie.guest_skills.filter(skill__key=GENIE_THREE_WISHES_SKILL_KEY).exists()

    monkeypatch.setattr(inventory_use, "inventory_random", _ScriptedRng(randoms=[0.0, 0.01]))
    res_24_owned = inventory_use.use_inventory_item(lamp_item, manor=manor, wish_option="growth")
    assert res_24_owned["genie_triggered"] is False

    # 模拟灯神被俘且尚未归还：统一与 summon_guest 规则一致，允许重新触发灯神奇遇
    captor_user = django_user_model.objects.create_user(username="lamp_captor", password="pass123")
    captor_manor = ensure_manor(captor_user)
    genie_tpl = genie.template
    genie.delete()
    prisoner = JailPrisoner.objects.create(
        captor=captor_manor,
        original_manor=manor,
        guest_template=genie_tpl,
        original_guest_name="灯神",
        captured_loyalty=60,
        status=JailPrisoner.Status.HELD,
    )
    assert (
        aladdin_lamp.manor_has_aladdin_guest(
            manor,
            template_key=GENIE_TEMPLATE_KEY,
            card_key=aladdin_lamp.GENIE_CARD_KEY,
        )
        is False
    )
    monkeypatch.setattr(inventory_use, "inventory_random", _ScriptedRng(randoms=[0.0, 0.01]))
    res_25_held = inventory_use.use_inventory_item(lamp_item, manor=manor, wish_option="growth")
    assert res_25_held["genie_triggered"] is True
    assert res_25_held["items"].get("genie_guest_card") == 1

    # 清除刚获得的门客卡后，俘虏处于待归还状态（PENDING_RETURN）同样不再视为已持有
    InventoryItem.objects.filter(manor=manor, template__key=aladdin_lamp.GENIE_CARD_KEY).delete()
    prisoner.status = JailPrisoner.Status.PENDING_RETURN
    prisoner.save(update_fields=["status"])
    assert (
        aladdin_lamp.manor_has_aladdin_guest(
            manor,
            template_key=GENIE_TEMPLATE_KEY,
            card_key=aladdin_lamp.GENIE_CARD_KEY,
        )
        is False
    )
    monkeypatch.setattr(inventory_use, "inventory_random", _ScriptedRng(randoms=[0.0, 0.01]))
    res_26_pending_return = inventory_use.use_inventory_item(lamp_item, manor=manor, wish_option="growth")
    assert res_26_pending_return["genie_triggered"] is True
    assert res_26_pending_return["items"].get("genie_guest_card") == 1


@pytest.mark.django_db
def test_jintong_and_yunv_work_passives_and_view_message(django_user_model, monkeypatch):
    _apply_aladdin_migration()
    user = django_user_model.objects.create_user(username="lamp_workers", password="pass123")
    manor = ensure_manor(user)
    manor.silver = 0
    manor.silver_capacity = 500000
    manor.save(update_fields=["silver", "silver_capacity"])

    _ensure_item_template("work_chest_large", "打工宝箱（大）", effect_type=ItemTemplate.EffectType.LOOT_BOX)
    work_tpl, _ = WorkTemplate.objects.update_or_create(
        key="test_lamp_senior_work",
        defaults={
            "name": "测试镖局",
            "description": "测试",
            "tier": WorkTemplate.Tier.SENIOR,
            "required_level": 1,
            "reward_silver": 9000,
            "work_duration": 14400,
            "display_order": 99,
        },
    )

    jintong_tpl = GuestTemplate.objects.get(key=JINTONG_TEMPLATE_KEY)
    yunv_tpl = GuestTemplate.objects.get(key=YUNV_TEMPLATE_KEY)
    jintong = create_guest_from_template(manor=manor, template=jintong_tpl)
    yunv = create_guest_from_template(manor=manor, template=yunv_tpl)

    # 金童：9000 * 2 = 18000 银两（额外 +100%）+ 1 个对应大箱
    a_jintong = WorkAssignment.objects.create(
        manor=manor,
        guest=jintong,
        work_template=work_tpl,
        status=WorkAssignment.Status.COMPLETED,
        complete_at=timezone.now() - timedelta(minutes=1),
        finished_at=timezone.now() - timedelta(minutes=1),
    )
    res_jt = work_service.claim_work_reward(a_jintong)
    assert res_jt["silver"] == 18000
    assert res_jt["item_quantity"] == 1
    assert res_jt["silver_bonus_applied"] is True
    assert res_jt["extra_chest_triggered"] is False

    # 校验页面提示文案同步为 +100%
    a_jintong_view = WorkAssignment.objects.create(
        manor=manor,
        guest=jintong,
        work_template=work_tpl,
        status=WorkAssignment.Status.COMPLETED,
        complete_at=timezone.now() - timedelta(minutes=1),
        finished_at=timezone.now() - timedelta(minutes=1),
    )
    browser = Client()
    assert browser.login(username="lamp_workers", password="pass123")
    jt_resp = browser.post(reverse("gameplay:claim_work_reward", args=[a_jintong_view.pk]), follow=True)
    assert "招财进宝：银两 +100%" in jt_resp.content.decode()
    InventoryItem.objects.filter(manor=manor, template__key="work_chest_large").update(quantity=1)

    # 玉女：命中 50% 额外箱子 -> 9000 银两 + 2 个对应大箱
    a_yunv_hit = WorkAssignment.objects.create(
        manor=manor,
        guest=yunv,
        work_template=work_tpl,
        status=WorkAssignment.Status.COMPLETED,
        complete_at=timezone.now() - timedelta(minutes=1),
        finished_at=timezone.now() - timedelta(minutes=1),
    )
    monkeypatch.setattr(work_service, "work_random", _ScriptedRng(randoms=[0.2]))
    browser = Client()
    assert browser.login(username="lamp_workers", password="pass123")
    response = browser.post(reverse("gameplay:claim_work_reward", args=[a_yunv_hit.pk]), follow=True)
    body = response.content.decode()
    assert "打工宝箱（大） ×2" in body
    assert "福匣添喜" in body
    assert InventoryItem.objects.get(manor=manor, template__key="work_chest_large").quantity == 3  # 1 + 2

    # 玉女：未命中 50% -> 仅 1 个箱子
    a_yunv_miss = WorkAssignment.objects.create(
        manor=manor,
        guest=yunv,
        work_template=work_tpl,
        status=WorkAssignment.Status.COMPLETED,
        complete_at=timezone.now() - timedelta(minutes=1),
        finished_at=timezone.now() - timedelta(minutes=1),
    )
    monkeypatch.setattr(work_service, "work_random", _ScriptedRng(randoms=[0.8]))
    res_yn_miss = work_service.claim_work_reward(a_yunv_miss)
    assert res_yn_miss["item_quantity"] == 1
    assert res_yn_miss["extra_chest_triggered"] is False


def test_genie_three_wishes_passive_guarantees_first_three_active_casts():
    three_wishes = {"key": GENIE_THREE_WISHES_SKILL_KEY, "name": "三愿奇术", "kind": "passive", "passive_config": {}}
    active_a = {
        "key": "city_felling_strike",
        "name": "倾城一击",
        "kind": "active",
        "targets": 1,
        "damage_formula": {"base": 500, "ally": {"force": 2.0}},
        "passive_config": {},
    }
    active_b = {
        "key": "dragon_roar",
        "name": "龙吟破阵",
        "kind": "active",
        "targets": 2,
        "damage_formula": {"base": 400, "ally": {"force": 1.5}},
        "passive_config": {},
    }

    def make_genie(skills):
        return Combatant(
            name="灯神",
            attack=400,
            defense=200,
            hp=30000,
            max_hp=30000,
            initial_hp=30000,
            side="attacker",
            rarity="purple",
            luck=5,  # 极低运势，配合 0.999 必然无法靠运势触发
            agility=240,
            priority=0,
            kind="guest",
            troop_strength=0,
            template_key=GENIE_TEMPLATE_KEY,
            force_attr=400,
            intellect_attr=120,
            defense_attr=200,
            guest_id=1,
            combatant_slot=1,
            level=60,
            skills=skills,
        )

    # 1) 未学主动技能时不消耗愿望次数
    no_active = make_genie([three_wishes])
    triggered = trigger_skills(
        no_active,
        _ScriptedRng(randoms=[0.999]),
        battle_engine_version=CURRENT_BATTLE_ENGINE_VERSION,
    )
    assert [s["key"] for s in triggered] == [GENIE_THREE_WISHES_SKILL_KEY]
    assert int(no_active.battle_state.get("_genie_three_wishes_used", 0)) == 0

    # 2) 全部主动技能处于冷却中时不消耗愿望次数
    cd_active = {
        **active_a,
        "key": "cooldown_strike",
        "passive_config": {"active": {"cooldown_rounds": 2}},
    }
    cd_genie = make_genie([three_wishes, cd_active])
    cd_genie.current_round = 1
    cd_genie.battle_state["_active_skill_ready_round"] = {"cooldown_strike": 3}
    triggered_cd = trigger_skills(
        cd_genie,
        _ScriptedRng(randoms=[0.999]),
        battle_engine_version=CURRENT_BATTLE_ENGINE_VERSION,
    )
    assert [s["key"] for s in triggered_cd] == [GENIE_THREE_WISHES_SKILL_KEY]
    assert int(cd_genie.battle_state.get("_genie_three_wishes_used", 0)) == 0

    # 3) 前 3 次实际攻击（含先锋回合与普通回合）必发主动技并记录战报被动，第 4 次回归运势判定
    genie = make_genie([three_wishes, active_a, active_b])
    enemy = Combatant(
        name="木桩",
        attack=50,
        defense=100,
        hp=200000,
        max_hp=200000,
        initial_hp=200000,
        side="defender",
        rarity="blue",
        luck=10,
        agility=50,
        priority=0,
        kind="guest",
        troop_strength=0,
        template_key="dummy_enemy",
        force_attr=50,
        intellect_attr=50,
        defense_attr=100,
        guest_id=2,
        combatant_slot=1,
        level=60,
    )

    for idx, priority in enumerate((-1, 0, 0), start=1):
        genie.current_round = idx
        log = perform_attack(
            genie,
            [genie],
            [enemy],
            _ScriptedRng(randoms=[0.999, 0.999, 0.999, 0.999]),
            round_priority=priority,
            battle_engine_version=CURRENT_BATTLE_ENGINE_VERSION,
        )
        assert log is not None
        assert any(name in {"倾城一击", "龙吟破阵"} for name in log.get("skills", []))
        passive_before = log.get("passive_events_before") or []
        assert any(
            ev.get("effect") == "三愿奇术" and f"第{idx}愿" in str(ev.get("message", "")) for ev in passive_before
        )

    # 第 4 次出手：愿望用尽，RNG=0.999 不会触发主动技能
    genie.current_round = 4
    fourth = trigger_skills(
        genie,
        _ScriptedRng(randoms=[0.999, 0.999]),
        battle_engine_version=CURRENT_BATTLE_ENGINE_VERSION,
        attacker_team=[genie],
        defender_team=[enemy],
    )
    assert [s["key"] for s in fourth] == [GENIE_THREE_WISHES_SKILL_KEY]


@pytest.mark.django_db
def test_aladdin_exclusive_skills_are_unforgettable(django_user_model):
    _apply_aladdin_migration()
    user = django_user_model.objects.create_user(username="lamp_unforgettable", password="pass123")
    manor = ensure_manor(user)
    for skill_key in (GENIE_THREE_WISHES_SKILL_KEY, JINTONG_WORK_SILVER_SKILL_KEY, YUNV_WORK_CHEST_SKILL_KEY):
        assert is_unforgettable_skill(skill_key) is True

    genie = create_guest_from_template(manor=manor, template=GuestTemplate.objects.get(key=GENIE_TEMPLATE_KEY))
    genie.status = GuestStatus.IDLE
    genie.save(update_fields=["status"])
    skill = Skill.objects.get(key=GENIE_THREE_WISHES_SKILL_KEY)
    guest_skill = GuestSkill.objects.get(guest=genie, skill=skill)
    with pytest.raises(GuestError, match="不可遗忘"):
        forget_guest_skill(genie, guest_skill.pk)


@pytest.mark.django_db
def test_warehouse_renders_aladdin_lamp_modal_without_footer_hint_and_submits_wish(django_user_model, monkeypatch):
    _apply_aladdin_migration()
    user = django_user_model.objects.create_user(username="lamp_ui_user", password="pass123")
    manor = ensure_manor(user)
    _seed_lamp_pool_templates()
    lamp_tpl = ItemTemplate.objects.get(key="aladdin_magic_lamp")
    lamp_item = InventoryItem.objects.create(manor=manor, template=lamp_tpl, quantity=2)

    browser = Client()
    assert browser.login(username="lamp_ui_user", password="pass123")

    page = browser.get(reverse("gameplay:warehouse"))
    assert page.status_code == 200
    html = page.content.decode()
    assert aladdin_lamp.OPENING_DIALOGUE_FIRST in html
    assert "给我找些好帮手" in html
    assert "让我庄园进些财" in html
    assert "帮门客长些本事" in html
    assert "赏件趁手的家伙" in html
    assert "绿 / 蓝 / 紫各色装备" not in html
    assert "小概率得波斯金丝软甲" not in html
    assert "经验桃子、经验菠萝" not in html
    assert "放大镜、招募卡" not in html
    assert "大批鸡鸭青牛" not in html
    assert "已擦亮" not in html
    assert "收服灯神" not in html

    monkeypatch.setattr(inventory_use, "inventory_random", _ScriptedRng(randoms=[0.90]))
    resp = browser.post(
        reverse("gameplay:use_item", args=[lamp_item.pk]),
        {"binding_mode": "unbound", "wish_option": "growth"},
        HTTP_X_REQUESTED_WITH="XMLHttpRequest",
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["success"] is True
    assert "洗髓丹 ×1" in data["message"]

    # 使用一次后，页面对话切换至第 2 次对应台词
    page2 = browser.get(reverse("gameplay:warehouse"))
    html2 = page2.content.decode()
    assert aladdin_lamp.OPENING_DIALOGUES_EARLY[0] in html2
    assert aladdin_lamp.OPENING_DIALOGUE_FIRST not in html2


@pytest.mark.django_db
def test_genie_encounter_separates_wish_reward_and_genie_notice_in_ajax_and_flash(django_user_model, monkeypatch):
    _apply_aladdin_migration()
    user = django_user_model.objects.create_user(username="lamp_split_msg", password="pass123")
    manor = ensure_manor(user)
    _seed_lamp_pool_templates()
    lamp_tpl = ItemTemplate.objects.get(key="aladdin_magic_lamp")
    lamp_item = InventoryItem.objects.create(manor=manor, template=lamp_tpl, quantity=3)

    manor.aladdin_lamp_wish_count = 20
    manor.save(update_fields=["aladdin_lamp_wish_count"])

    browser = Client()
    assert browser.login(username="lamp_split_msg", password="pass123")

    # 1) AJAX：本次许愿结果在 message，获得灯神单独拆到 extra_messages
    monkeypatch.setattr(inventory_use, "inventory_random", _ScriptedRng(randoms=[0.90, 0.01]))
    resp = browser.post(
        reverse("gameplay:use_item", args=[lamp_item.pk]),
        {"binding_mode": "unbound", "wish_option": "growth"},
        HTTP_X_REQUESTED_WITH="XMLHttpRequest",
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["success"] is True
    assert data["message"].startswith("阿拉丁神灯 使用成功：\n")
    assert "\n\n获得：洗髓丹 ×1" in data["message"]
    assert aladdin_lamp.GENIE_ENCOUNTER_DIALOGUE not in data["message"]
    assert "灯神门客卡" not in data["message"]

    assert len(data["extra_messages"]) == 1
    genie_notice = data["extra_messages"][0]
    assert genie_notice["title"] == "奇遇 · 灯神现身"
    assert aladdin_lamp.GENIE_ENCOUNTER_DIALOGUE in genie_notice["message"]
    assert "\n\n额外获得：灯神门客卡 ×1" in genie_notice["message"]

    # 2) 非 AJAX 降级：清空灯神门客卡后再次触发，应产出两条独立的 Django flash 消息
    InventoryItem.objects.filter(manor=manor, template__key="genie_guest_card").delete()
    monkeypatch.setattr(inventory_use, "inventory_random", _ScriptedRng(randoms=[0.90, 0.01]))
    resp_html = browser.post(
        reverse("gameplay:use_item", args=[lamp_item.pk]),
        {"binding_mode": "unbound", "wish_option": "growth"},
        follow=True,
    )
    assert resp_html.status_code == 200
    flash_messages = [str(m) for m in resp_html.context["messages"]]
    assert len(flash_messages) == 2
    assert "\n\n获得：洗髓丹 ×1" in flash_messages[0]
    assert "灯神门客卡" not in flash_messages[0]
    assert flash_messages[1].startswith("【奇遇 · 灯神现身】\n")
    assert "\n\n额外获得：灯神门客卡 ×1" in flash_messages[1]


def test_aladdin_yaml_uses_updated_genie_jpeg_avatar():
    import yaml

    aladdin = yaml.safe_load((ROOT / "data" / "guests" / "aladdin_lamp.yaml").read_text(encoding="utf-8"))
    genie = next(row for row in aladdin["heroes"]["purple"] if row["key"] == GENIE_TEMPLATE_KEY)
    assert genie["avatar"] == "灯神.jpeg"
    assert (ROOT / "data" / "images" / "guests" / genie["avatar"]).is_file()


@pytest.mark.django_db
def test_migration_0121_overwrites_stale_genie_webp_and_updates_template(tmp_path, monkeypatch):
    from django.conf import settings
    from django.core.files.base import ContentFile
    from django.core.files.storage import default_storage

    from core.utils.image_utils import compress_and_resize_image
    from guests.avatar import get_guest_avatar_asset_name

    migration_0121 = import_module("guests.migrations.0121_genie_avatar_update")
    monkeypatch.setattr(settings, "MEDIA_ROOT", tmp_path)
    default_storage._wrapped.__dict__.pop("base_location", None)
    default_storage._wrapped.__dict__.pop("location", None)

    expected_asset = get_guest_avatar_asset_name("灯神.jpeg")
    stale_bytes = b"STALE_OLD_GENIE_WEBP_BYTES"
    default_storage.save(expected_asset, ContentFile(stale_bytes))
    assert default_storage.open(expected_asset, "rb").read() == stale_bytes

    template, _ = GuestTemplate.objects.update_or_create(
        key=GENIE_TEMPLATE_KEY,
        defaults={
            "name": "灯神",
            "archetype": "military",
            "rarity": "purple",
            "avatar": "guests/old_genie.webp",
        },
    )

    schema_editor = SimpleNamespace(connection=connection)
    migration_0121.apply_genie_avatar_update(apps, schema_editor)
    migration_0121.apply_genie_avatar_update(apps, schema_editor)

    template.refresh_from_db()
    assert template.avatar.name == expected_asset
    assert default_storage.exists(expected_asset)

    expected_content, _ = compress_and_resize_image(
        ROOT / "data" / "images" / "guests" / "灯神.jpeg",
        max_size=(400, 400),
        quality=85,
        convert_to_webp=True,
    )
    actual_bytes = default_storage.open(expected_asset, "rb").read()
    assert actual_bytes != stale_bytes
    assert actual_bytes == expected_content.read()
