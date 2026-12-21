import random

import pytest

from gameplay.models import InventoryItem, ItemTemplate
from gameplay.services.inventory.guest_item_selector import build_guest_item_selection_context
from gameplay.services.inventory.guest_items import use_xisuidan
from gameplay.services.manor.core import ensure_manor
from guests.growth_engine import build_growth_reroll_message, compute_xisuidan_growth_cap, reroll_guest_growth
from guests.models import CustomGuestProgress, Guest, GuestArchetype, GuestRarity, GuestTemplate


class _TierRng(random.Random):
    """可控洗髓档位与增量的确定性 RNG。"""

    def __init__(self, tier_roll: float, gain_value: int):
        super().__init__(42)
        self._tier_roll = tier_roll
        self._gain_value = gain_value
        self._tier_used = False
        self._gain_used = False

    def random(self) -> float:
        if not self._tier_used:
            self._tier_used = True
            return self._tier_roll
        return super().random()

    def randint(self, a: int, b: int) -> int:
        if not self._gain_used:
            self._gain_used = True
            assert a <= self._gain_value <= b
            return self._gain_value
        return super().randint(a, b)


@pytest.mark.django_db
def test_use_xisuidan_rerolls_growth_from_current_stats(monkeypatch, django_user_model):
    user = django_user_model.objects.create_user(username="xisuidan_player", password="pass123")
    manor = ensure_manor(user)

    template = GuestTemplate.objects.create(
        key="xisuidan_guest_tpl",
        name="洗髓测试门客",
        archetype=GuestArchetype.MILITARY,
        rarity=GuestRarity.BLUE,
        base_attack=100,
        base_intellect=90,
        base_defense=80,
        base_agility=70,
        base_luck=60,
        growth_range=[12, 13],
    )
    guest = Guest.objects.create(
        manor=manor,
        template=template,
        level=100,
        force=115,
        intellect=102,
        defense_stat=93,
        agility=81,
        initial_force=100,
        initial_intellect=90,
        initial_defense=80,
        initial_agility=70,
        allocated_force=5,
        allocated_intellect=2,
        allocated_defense=3,
        allocated_agility=1,
    )

    item_template = ItemTemplate.objects.create(
        key="xisuidan_item_tpl",
        name="洗髓丹",
        effect_type=ItemTemplate.EffectType.TOOL,
        effect_payload={"action": "reroll_growth"},
    )
    item = InventoryItem.objects.create(manor=manor, template=item_template, quantity=1)

    # 等级 100、区间 [12, 13] -> cap = round(99 * 12.7) = 1257；原成长 40 远低于均值，救废重投 1130 直接胜出。
    def fake_allocate_level_up_attributes(_guest, levels=1, rng=None):
        assert _guest.pk == guest.pk
        assert levels == 99
        return {"force": 230, "intellect": 300, "defense": 250, "agility": 350}

    monkeypatch.setattr("guests.growth_engine.allocate_level_up_attributes", fake_allocate_level_up_attributes)

    result = use_xisuidan(manor, item, guest.id)

    guest.refresh_from_db()
    assert guest.force == 335
    assert guest.intellect == 392
    assert guest.defense_stat == 333
    assert guest.agility == 421
    assert guest.xisuidan_used == 1
    assert not InventoryItem.objects.filter(pk=item.pk).exists()

    assert result["old_total"] == 40
    assert result["new_total"] == 1130
    assert result["growth_cap"] == 1257
    assert result["growth_diff"] == 1090
    assert result["growth_tier"] == "rescue"
    assert result["changes"] == {"force": 220, "intellect": 290, "defense": 240, "agility": 340}


@pytest.mark.django_db
def test_xisuidan_tiers_cap_and_custom_guest_enhancement_scaling(django_user_model):
    user = django_user_model.objects.create_user(username="xisuidan_tiers", password="pass123")
    manor = ensure_manor(user)

    orange_tpl = GuestTemplate.objects.create(
        key="xisuidan_orange_std",
        name="标准橙将",
        archetype=GuestArchetype.MILITARY,
        rarity=GuestRarity.ORANGE,
        base_attack=50,
        base_intellect=50,
        base_defense=50,
        base_agility=50,
        base_luck=90,
        growth_range=[8, 14],
    )
    dishitian_tpl = GuestTemplate.objects.create(
        key="xisuidan_top_orange",
        name="顶尖橙将",
        archetype=GuestArchetype.MILITARY,
        rarity=GuestRarity.ORANGE,
        base_attack=50,
        base_intellect=50,
        base_defense=50,
        base_agility=50,
        base_luck=90,
        growth_range=[9, 14],
    )
    custom_tpl, _ = GuestTemplate.objects.update_or_create(
        key="custom_guest_orange",
        defaults={
            "name": "专属门客",
            "archetype": GuestArchetype.MILITARY,
            "rarity": GuestRarity.ORANGE,
            "base_attack": 45,
            "base_intellect": 50,
            "base_defense": 24,
            "base_agility": 52,
            "base_luck": 165,
            "growth_range": [6, 14],
        },
    )

    guest = Guest.objects.create(
        manor=manor,
        template=orange_tpl,
        level=100,
        initial_force=50,
        initial_intellect=50,
        initial_defense=50,
        initial_agility=50,
        force=325,
        intellect=325,
        defense_stat=325,
        agility=325,
    )  # 初始升级成长 1100
    top_guest = Guest.objects.create(manor=manor, template=dishitian_tpl, level=100)
    custom = Guest.objects.create(
        manor=manor,
        template=custom_tpl,
        level=100,
        initial_force=45,
        initial_intellect=50,
        initial_defense=24,
        initial_agility=52,
        force=345,
        intellect=350,
        defense_stat=324,
        agility=352,
    )
    progress, _ = CustomGuestProgress.objects.update_or_create(
        manor=manor,
        defaults={"guest": custom, "enhancement_level": 0},
    )

    # 校验普通门客 70% 分位封顶与专属门客理论满上限（max * 99）
    assert compute_xisuidan_growth_cap(guest) == 1208
    assert compute_xisuidan_growth_cap(top_guest) == 1238
    assert compute_xisuidan_growth_cap(custom) == 1386
    progress.enhancement_level = 1
    progress.save(update_fields=["enhancement_level"])
    custom.refresh_from_db()
    assert compute_xisuidan_growth_cap(custom) == 1485
    progress.enhancement_level = 2
    progress.save(update_fields=["enhancement_level"])
    custom.refresh_from_db()
    assert compute_xisuidan_growth_cap(custom) == 1584

    def low_rescue(*_a, **_kw):
        return {"force": 200, "intellect": 200, "defense": 200, "agility": 200}

    # 1. 75% 稳步档 (+6，区间 4~8)：1100 -> 1106
    r_steady = reroll_guest_growth(guest, rng=_TierRng(0.50, 6), allocate_level_up_attributes_func=low_rescue)
    assert r_steady.tier == "steady"
    assert r_steady.growth_diff == 6
    assert r_steady.new_total == 1106
    assert "洗髓成功！" in build_growth_reroll_message(guest.display_name, r_steady)
    assert "1100→1106/1208" in build_growth_reroll_message(guest.display_name, r_steady)

    # 2. 20% 洗髓小成 (+18)：1106 -> 1124
    r_break = reroll_guest_growth(guest, rng=_TierRng(0.10, 18), allocate_level_up_attributes_func=low_rescue)
    assert r_break.tier == "breakthrough"
    assert r_break.growth_diff == 18
    assert r_break.new_total == 1124
    assert "洗髓小成！" in build_growth_reroll_message(guest.display_name, r_break)

    # 3. 5% 洗髓顿悟 (+36)：1124 -> 1160
    r_enlight = reroll_guest_growth(guest, rng=_TierRng(0.02, 36), allocate_level_up_attributes_func=low_rescue)
    assert r_enlight.tier == "enlightenment"
    assert r_enlight.growth_diff == 36
    assert r_enlight.new_total == 1160
    assert "洗髓顿悟！" in build_growth_reroll_message(guest.display_name, r_enlight)

    # 4. 接近上限时截断于 cap=1208；满上限后仅重分配四维不再涨点
    reroll_guest_growth(guest, rng=_TierRng(0.01, 40), allocate_level_up_attributes_func=low_rescue)  # 1200
    r_cap = reroll_guest_growth(guest, rng=_TierRng(0.01, 30), allocate_level_up_attributes_func=low_rescue)
    assert r_cap.new_total == 1208
    assert r_cap.growth_diff == 8
    assert "已达洗髓上限" in build_growth_reroll_message(guest.display_name, r_cap)

    r_after_cap = reroll_guest_growth(guest, rng=_TierRng(0.01, 35), allocate_level_up_attributes_func=low_rescue)
    assert r_after_cap.tier == "capped"
    assert r_after_cap.new_total == 1208
    assert r_after_cap.growth_diff == 0
    assert "已达洗髓上限" in build_growth_reroll_message(guest.display_name, r_after_cap)

    # 5. 历史超封顶门客洗髓后保留原高总点数不降低，仅重分配四维
    legacy_high = Guest.objects.create(
        manor=manor,
        template=orange_tpl,
        level=100,
        initial_force=50,
        initial_intellect=50,
        initial_defense=50,
        initial_agility=50,
        force=360,
        intellect=360,
        defense_stat=360,
        agility=360,
    )  # 升级成长 1240 > cap 1208
    r_legacy = reroll_guest_growth(legacy_high, rng=_TierRng(0.50, 8), allocate_level_up_attributes_func=low_rescue)
    assert r_legacy.tier == "capped"
    assert r_legacy.old_total == 1240
    assert r_legacy.new_total == 1240
    assert r_legacy.growth_diff == 0

    # 6. 校验仓库选人弹窗挂载当前成长/上限/是否专属标记
    sel = build_guest_item_selection_context(
        manor,
        eligible_guests=[guest, custom],
        tool_payloads=[{"action": "reroll_growth"}],
        required_actions={"reroll_growth"},
    )
    by_id = {g.id: g for g in sel.guests_for_xisuidan}
    assert by_id[guest.id].xisuidan_growth_total == 1208
    assert by_id[guest.id].xisuidan_growth_cap == 1208
    assert by_id[guest.id].xisuidan_growth_capped is True
    assert by_id[guest.id].xisuidan_is_custom is False
    assert by_id[custom.id].xisuidan_growth_total == 1200
    assert by_id[custom.id].xisuidan_growth_cap == 1584
    assert by_id[custom.id].xisuidan_growth_capped is False
    assert by_id[custom.id].xisuidan_is_custom is True

    # 7. 专属门客橙+2 可突破旧 1287 限制，一直洗到 16 * 99 = 1584 封顶
    custom.force = custom.initial_force + 1570
    custom.intellect = custom.initial_intellect
    custom.defense_stat = custom.initial_defense
    custom.agility = custom.initial_agility
    custom.save(update_fields=["force", "intellect", "defense_stat", "agility"])
    r_custom_cap = reroll_guest_growth(custom, rng=_TierRng(0.01, 30), allocate_level_up_attributes_func=low_rescue)
    assert r_custom_cap.old_total == 1570
    assert r_custom_cap.new_total == 1584
    assert r_custom_cap.growth_diff == 14
    assert r_custom_cap.growth_cap == 1584
    r_custom_after = reroll_guest_growth(custom, rng=_TierRng(0.01, 30), allocate_level_up_attributes_func=low_rescue)
    assert r_custom_after.tier == "capped"
    assert r_custom_after.new_total == 1584
    assert r_custom_after.growth_diff == 0


@pytest.mark.django_db
def test_use_xisuidan_rejects_under_level_normal_guest_and_tolerates_missing_custom_progress(django_user_model):
    from core.exceptions import GuestItemConfigurationError

    user = django_user_model.objects.create_user(username="xisuidan_level_guard", password="pass123")
    manor = ensure_manor(user)
    normal_tpl = GuestTemplate.objects.create(
        key="xisuidan_low_level_tpl",
        name="未满级门客",
        archetype=GuestArchetype.MILITARY,
        rarity=GuestRarity.BLUE,
        growth_range=[5, 9],
    )
    low_guest = Guest.objects.create(manor=manor, template=normal_tpl, level=50)
    item_tpl = ItemTemplate.objects.create(
        key="xisuidan_level_guard_item",
        name="洗髓丹",
        effect_type=ItemTemplate.EffectType.TOOL,
        effect_payload={"action": "reroll_growth"},
    )
    item = InventoryItem.objects.create(manor=manor, template=item_tpl, quantity=1)

    with pytest.raises(GuestItemConfigurationError, match="100 级"):
        use_xisuidan(manor, item, low_guest.pk)
    item.refresh_from_db()
    assert item.quantity == 1

    # 橙阶专属门客即使缺少 CustomGuestProgress 记录，打开仓库选人也不应崩溃（按强化 +0 兜底）
    custom_tpl, _ = GuestTemplate.objects.get_or_create(
        key="custom_guest_orange",
        defaults={
            "name": "专属橙客无进度",
            "archetype": GuestArchetype.MILITARY,
            "rarity": GuestRarity.ORANGE,
        },
    )
    orphan_custom = Guest.objects.create(manor=manor, template=custom_tpl, level=100)
    sel = build_guest_item_selection_context(
        manor,
        eligible_guests=[orphan_custom],
        tool_payloads=[{"action": "reroll_growth"}],
        required_actions={"reroll_growth"},
    )
    assert len(sel.guests_for_xisuidan) == 1
    # 橙阶专属基础 [6, 14] -> 理论满上限 99 * 14 = 1386
    assert sel.guests_for_xisuidan[0].xisuidan_growth_cap == 1386
