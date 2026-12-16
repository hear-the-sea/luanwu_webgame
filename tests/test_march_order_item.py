"""「行军令」道具配置、乱舞商城兑换、24小时刷新、全个人出征-20%耗时与首页事件倒计时测试。"""

from __future__ import annotations

from datetime import timedelta
from importlib import import_module
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from django.apps import apps
from django.db import connection
from django.test import Client, override_settings
from django.urls import reverse
from django.utils import timezone

from core.game_data.item_catalog import load_item_templates_payload
from core.utils.yaml_validators import validate_item_templates, validate_luanwu_shop
from gameplay.models import InventoryItem, ItemTemplate, PlayerTechnology
from gameplay.selectors.home import get_home_context
from gameplay.services import luanwu_shop
from gameplay.services.inventory.use import use_inventory_item
from gameplay.services.manor.core import ensure_manor
from gameplay.services.march_order import (
    MARCH_ORDER_ITEM_KEY,
    MARCH_ORDER_TIME_MULTIPLIER,
    activate_march_order,
    get_march_order_time_multiplier,
)
from gameplay.services.missions_impl.launch_command import prepare_launch_inputs
from gameplay.services.raid.combat.travel import calculate_raid_travel_time
from gameplay.services.raid.map_search import get_manor_public_info
from gameplay.services.raid.scout import calculate_scout_travel_time
from gameplay.services.season.march import travel_time_seconds as season_travel_time_seconds
from gameplay.services.technology import get_march_speed_bonus, get_march_time_factor
from gameplay.utils.resource_calculator import calculate_travel_time
from tests.test_season_rallies import rally_world as _rally_world_fixture  # noqa: F401

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "data"
migration_0363 = import_module("gameplay.migrations.0363_march_order_item")


def test_march_order_yaml_schema_and_icon_asset():
    items_doc = load_item_templates_payload(DATA / "item_templates.yaml")
    shop_doc = yaml.safe_load((DATA / "luanwu_shop.yaml").read_text(encoding="utf-8"))
    assert validate_item_templates(items_doc).is_valid
    item_keys = {row["key"] for row in items_doc["items"]}
    assert validate_luanwu_shop(shop_doc, item_keys=item_keys).is_valid

    entry = next(row for row in items_doc["items"] if row["key"] == MARCH_ORDER_ITEM_KEY)
    assert entry["name"] == "行军令"
    assert entry["effect_type"] == "tool"
    assert entry["is_usable"] is True
    assert entry["image"] == "march_order.png"
    assert (DATA / "images" / "items" / entry["image"]).is_file()
    assert entry["effect_payload"] == {
        "action": "march_order_boost",
        "duration": 86400,
        "reduction_percent": 20,
    }

    shop_entry = next(row for row in shop_doc["items"] if row["key"] == MARCH_ORDER_ITEM_KEY)
    assert shop_entry["price"] == 5
    assert shop_entry["item_key"] == MARCH_ORDER_ITEM_KEY
    assert shop_entry["reward_type"] == "item"
    assert shop_entry["reward_quantity"] == 1


@pytest.mark.django_db
def test_migration_0363_luanwu_purchase_and_use_refreshes_24h(tmp_path, django_user_model):
    with override_settings(MEDIA_ROOT=str(tmp_path)):
        schema = SimpleNamespace(connection=connection)
        migration_0363.apply_march_order_item(apps, schema)
        migration_0363.apply_march_order_item(apps, schema)

        tpl = ItemTemplate.objects.get(key=MARCH_ORDER_ITEM_KEY)
        assert tpl.name == "行军令"
        assert tpl.is_usable is True
        assert tpl.image.name.startswith("items/")

        user = django_user_model.objects.create_user(username="march_order_buyer", password="pass123")
        manor = ensure_manor(user)
        coin, _ = ItemTemplate.objects.update_or_create(
            key="chunqiu_coin",
            defaults={"name": "春秋币", "effect_type": ItemTemplate.EffectType.RESOURCE},
        )
        InventoryItem.objects.create(manor=manor, template=coin, quantity=12)

        luanwu_shop.clear_luanwu_shop_config_cache()
        bought = luanwu_shop.purchase_luanwu_shop_item(manor, MARCH_ORDER_ITEM_KEY, quantity=2)
        assert bought["total_cost"] == 10
        assert bought["granted_items"] == {MARCH_ORDER_ITEM_KEY: 2}
        assert InventoryItem.objects.get(manor=manor, template=coin).quantity == 2

        inv = InventoryItem.objects.get(manor=manor, template=tpl)
        assert inv.quantity == 2
        assert inv.effect_summary == "24小时内个人出征时间 -20%"

        # 首次使用：激活 24 小时
        t1 = timezone.now()
        result1 = use_inventory_item(inv, manor)
        manor.refresh_from_db()
        inv.refresh_from_db()
        assert inv.quantity == 1
        assert result1["reduction_percent"] == 20
        assert result1["duration_hours"] == 24
        assert manor.is_under_march_order is True
        assert manor.march_order_until is not None
        assert abs((manor.march_order_until - (t1 + timedelta(hours=24))).total_seconds()) < 10

        # 生效期内将剩余时间调为 10 小时，再次使用应刷新重置为 24 小时（非叠加至 34 小时）
        manor.march_order_until = timezone.now() + timedelta(hours=10)
        manor.save(update_fields=["march_order_until"])
        t2 = timezone.now()
        use_inventory_item(inv, manor)
        manor.refresh_from_db()
        assert not InventoryItem.objects.filter(pk=inv.pk).exists()
        assert manor.march_order_until is not None
        remaining_hours = (manor.march_order_until - t2).total_seconds() / 3600.0
        assert 23.9 <= remaining_hours <= 24.1


@pytest.mark.django_db
def test_march_order_reduces_all_personal_expeditions_by_20_percent(django_user_model):
    attacker_user = django_user_model.objects.create_user(username="march_order_atk", password="pass123")
    defender_user = django_user_model.objects.create_user(username="march_order_dfd", password="pass123")
    attacker = ensure_manor(attacker_user)
    defender = ensure_manor(defender_user)
    attacker.region = "region_a"
    attacker.coordinate_x = 0
    attacker.coordinate_y = 0
    attacker.save(update_fields=["region", "coordinate_x", "coordinate_y"])
    defender.region = "region_a"
    defender.coordinate_x = 60
    defender.coordinate_y = 0
    defender.save(update_fields=["region", "coordinate_x", "coordinate_y"])

    guest = SimpleNamespace(agility=160)
    # 叠加满级行军术（+50% 速度）测试二者协同生效
    PlayerTechnology.objects.create(manor=attacker, tech_key="march_art", level=10)

    assert get_march_order_time_multiplier(attacker) == pytest.approx(1.0)
    assert get_march_time_factor(attacker) == pytest.approx(1.0 / 1.5)
    raid_before = calculate_raid_travel_time(attacker, defender, [guest], {})
    public_before = get_manor_public_info(defender, viewer=attacker)
    scout_before = calculate_scout_travel_time(attacker, defender)
    mission_before = calculate_travel_time(1200, [guest], {}, {}, march_speed_bonus=get_march_speed_bonus(attacker))
    season_before = season_travel_time_seconds(1200, [guest], {}, march_speed_bonus=get_march_speed_bonus(attacker))

    activate_march_order(attacker)
    assert get_march_order_time_multiplier(attacker) == pytest.approx(MARCH_ORDER_TIME_MULTIPLIER)
    assert get_march_time_factor(attacker) == pytest.approx((1.0 / 1.5) * 0.8)

    raid_after = calculate_raid_travel_time(attacker, defender, [guest], {})
    public_after = get_manor_public_info(defender, viewer=attacker)
    scout_after = calculate_scout_travel_time(attacker, defender)
    mission_after = calculate_travel_time(
        1200,
        [guest],
        {},
        {},
        march_speed_bonus=get_march_speed_bonus(attacker),
        march_time_multiplier=get_march_order_time_multiplier(attacker),
    )
    season_after = season_travel_time_seconds(
        1200,
        [guest],
        {},
        march_speed_bonus=get_march_speed_bonus(attacker),
        march_time_multiplier=get_march_order_time_multiplier(attacker),
    )

    assert raid_after < raid_before
    assert public_after["travel_march_factor"] == pytest.approx((1.0 / 1.5) * 0.8)
    assert public_after["travel_time"] < public_before["travel_time"]
    assert scout_after == int(scout_before * 0.8)
    assert mission_after == int(mission_before * 0.8)
    assert season_after == int(season_before * 0.8)

    # 防守任务为敌军来袭，不受己方行军令影响
    defense_mission = SimpleNamespace(is_defense=True, base_travel_time=1800)
    _, _, defense_seconds = prepare_launch_inputs(
        attacker,
        defense_mission,
        [],
        {},
        scale_duration=lambda value, minimum=1: max(minimum, int(value)),
    )
    assert defense_seconds == 1800

    # 到期后自动失效
    attacker.march_order_until = timezone.now() - timedelta(seconds=5)
    attacker.save(update_fields=["march_order_until"])
    assert attacker.is_under_march_order is False
    assert get_march_order_time_multiplier(attacker) == pytest.approx(1.0)
    assert get_march_time_factor(attacker) == pytest.approx(1.0 / 1.5)


@pytest.mark.django_db
def test_home_events_panel_shows_march_order_countdown_only_while_active(django_user_model):
    user = django_user_model.objects.create_user(username="march_order_home", password="pass123")
    manor = ensure_manor(user)
    browser = Client()
    assert browser.login(username="march_order_home", password="pass123")

    # 未启用时首页事件不显示行军令
    ctx_inactive = get_home_context(manor)
    assert ctx_inactive["active_march_order"] is None
    resp_inactive = browser.get(reverse("home"))
    assert resp_inactive.status_code == 200
    body_inactive = resp_inactive.content.decode()
    assert "个人出征时间 -20%" not in body_inactive
    assert "暂无进行中的事件" in body_inactive

    # 激活后首页「=事件=」展示行军令名称、减时说明与实时倒计时，不再显示空状态
    expires_at = activate_march_order(manor)
    ctx_active = get_home_context(manor)
    assert ctx_active["active_march_order"] == {
        "expires_at": expires_at,
        "reduction_percent": 20,
    }
    resp_active = browser.get(reverse("home"))
    assert resp_active.status_code == 200
    body_active = resp_active.content.decode()
    assert "行军令" in body_active
    assert "个人出征时间 -20%" in body_active
    assert 'data-complete-text="已结束"' in body_active
    assert "暂无进行中的事件" not in body_active

    # 过期后首页事件自动消失
    manor.march_order_until = timezone.now() - timedelta(seconds=1)
    manor.save(update_fields=["march_order_until"])
    resp_expired = browser.get(reverse("home"))
    assert resp_expired.status_code == 200
    body_expired = resp_expired.content.decode()
    assert "个人出征时间 -20%" not in body_expired
    assert "暂无进行中的事件" in body_expired


@pytest.mark.django_db
def test_season_march_order_applies_to_personal_dispatch_but_excludes_rally(request, monkeypatch):
    from gameplay.services.season import expeditions
    from tests.test_season_rallies import army_payload, command

    season, player, clock = request.getfixturevalue("_rally_world_fixture")
    captured: list[float] = []
    real_travel = expeditions.travel_time_seconds

    def _spy_travel(*args, **kwargs):
        captured.append(float(kwargs.get("march_time_multiplier", 1.0)))
        return real_travel(*args, **kwargs)

    monkeypatch.setattr(expeditions, "travel_time_seconds", _spy_travel)

    # 1) 个人驻守/出征（rally=None）：行军令生效，乘数应为 0.8（选用全时段开放的 mountain:gate 避免受周末古城窗口影响）
    member_personal, guests_personal = player()
    activate_march_order(member_personal.manor, now=clock[0])
    site = season.sites.get(key="mountain:gate")
    site.owner = member_personal.faction
    site.save(update_fields=["owner"])
    command(member_personal, "dispatch", army_payload(guests_personal, key=site.key, mode="garrison"))
    assert captured[-1] == pytest.approx(MARCH_ORDER_TIME_MULTIPLIER)

    # 2) 联军集结（rally is not None）：排除个人行军令，乘数保持 1.0
    member_rally, guests_rally = player()
    activate_march_order(member_rally.manor, now=clock[0])
    site.owner = ""
    site.save(update_fields=["owner"])
    command(
        member_rally,
        "rally_create",
        {**army_payload(guests_rally, key=site.key), "rally_target_members": 2},
    )
    assert captured[-1] == pytest.approx(1.0)
