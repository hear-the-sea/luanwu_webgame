"""安全加固回归测试：隐藏图纸直领下线、库存扣减正整数校验、参数异常防护与变更接口限流。"""

from __future__ import annotations

import pytest
from django.core.cache import cache
from django.db import transaction
from django.http import Http404
from django.test import RequestFactory
from django.urls import NoReverseMatch, reverse

from core.exceptions import GameError
from gameplay.models import InventoryItem, ItemTemplate
from gameplay.services.inventory.core import (
    consume_inventory_item,
    consume_inventory_item_for_manor_locked,
    consume_inventory_item_locked,
)
from gameplay.services.manor.core import ensure_manor
from guilds.models import Guild, GuildBlueprintRewardClaim, GuildMember
from guilds.services.blueprint_rewards import WEEKLY_BLUEPRINT_CAPS, claim_guild_blueprint_reward
from guilds.views.blueprint_rewards import claim_blueprint_reward

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def _isolate_security_test_cache():
    cache.clear()
    yield
    cache.clear()


def _create_member(django_user_model, username: str) -> tuple[object, GuildMember]:
    user = django_user_model.objects.create_user(username=username, password="pass12345")
    ensure_manor(user)
    guild = Guild.objects.create(name=f"帮会_{username}", founder=user)
    member = GuildMember.objects.create(guild=guild, user=user, weekly_contribution=10)
    return user, member


def test_legacy_guild_blueprint_claim_route_is_disabled(client, django_user_model) -> None:
    user, member = _create_member(django_user_model, "sec_bp_route")
    client.force_login(user)

    with pytest.raises(NoReverseMatch):
        reverse("guilds:claim_blueprint_reward", kwargs={"blueprint_key": "blueprint_feiyuan"})

    response = client.post("/guilds/blueprints/blueprint_feiyuan/claim/")

    assert response.status_code == 404
    assert not GuildBlueprintRewardClaim.objects.filter(member=member).exists()
    assert not InventoryItem.objects.filter(manor=user.manor, template__key="blueprint_feiyuan").exists()


def test_legacy_guild_blueprint_claim_view_raises_404_if_called_directly(django_user_model) -> None:
    user, _member = _create_member(django_user_model, "sec_bp_direct")
    request = RequestFactory().post("/guilds/blueprints/blueprint_feiyuan/claim/")
    request.user = user

    with pytest.raises(Http404):
        claim_blueprint_reward(request, "blueprint_feiyuan")


def test_guild_blueprint_service_cap_error_uses_chinese_rarity_label(monkeypatch, django_user_model) -> None:
    user, member = _create_member(django_user_model, "sec_bp_cap_label")

    class _OrangeBlueprint:
        key = "blueprint_feiyuan"
        rarity = "orange"

    monkeypatch.setattr(
        "guilds.services.blueprint_rewards.load_blueprint_catalog",
        lambda: {_OrangeBlueprint.key: _OrangeBlueprint()},
    )
    monkeypatch.setattr(
        "guilds.services.blueprint_rewards.load_guild_rules",
        lambda: {"blueprint_rewards": {"choices": {"orange": [_OrangeBlueprint.key]}}},
    )
    monkeypatch.setattr("guilds.services.blueprint_rewards.add_item_to_inventory_locked", lambda *_a, **_kw: None)

    for _ in range(WEEKLY_BLUEPRINT_CAPS["orange"]):
        claim_guild_blueprint_reward(member, _OrangeBlueprint.key)

    with pytest.raises(ValueError, match="本周橙色图纸领取次数已达上限"):
        claim_guild_blueprint_reward(member, _OrangeBlueprint.key)


@pytest.mark.parametrize("invalid_amount", [0, -1, -100, True, False, None])
def test_inventory_consume_helpers_reject_non_positive_and_bool_amounts(
    django_user_model,
    invalid_amount,
) -> None:
    user = django_user_model.objects.create_user(username=f"sec_inv_{invalid_amount!r}", password="pass12345")
    manor = ensure_manor(user)
    template, _ = ItemTemplate.objects.get_or_create(
        key="sec_test_consume_item",
        defaults={
            "name": "安全校验道具",
            "effect_type": ItemTemplate.EffectType.TOOL,
            "rarity": "blue",
            "price": 100,
        },
    )
    item = InventoryItem.objects.create(
        manor=manor,
        template=template,
        quantity=5,
        storage_location=InventoryItem.StorageLocation.WAREHOUSE,
    )

    with pytest.raises(GameError):
        with transaction.atomic():
            locked = InventoryItem.objects.select_for_update().get(pk=item.pk)
            consume_inventory_item_locked(locked, invalid_amount)

    with pytest.raises(GameError):
        with transaction.atomic():
            consume_inventory_item_for_manor_locked(manor, template.key, invalid_amount)

    with pytest.raises(GameError):
        consume_inventory_item(item, invalid_amount)

    with pytest.raises(GameError):
        consume_inventory_item(manor, template.key, invalid_amount)

    item.refresh_from_db()
    assert item.quantity == 5


def test_arena_coop_register_rejects_malformed_guest_ids_without_500(client, django_user_model) -> None:
    cache.clear()
    user = django_user_model.objects.create_user(username="sec_coop_bad_id", password="pass12345")
    ensure_manor(user)
    client.force_login(user)

    response = client.post(
        reverse("gameplay:arena_coop_register"),
        {"guest_ids": ["not-an-int"]},
    )

    assert response.status_code == 302


def test_claim_all_attachments_is_rate_limited(client, django_user_model) -> None:
    cache.clear()
    user = django_user_model.objects.create_user(username="sec_rl_msg_all", password="pass12345")
    ensure_manor(user)
    client.force_login(user)
    url = reverse("gameplay:claim_all_attachments")

    for _ in range(15):
        resp = client.post(url, HTTP_ACCEPT="application/json")
        assert resp.status_code == 200

    blocked = client.post(url, HTTP_ACCEPT="application/json")
    assert blocked.status_code == 429


def test_jail_html_and_json_recruit_endpoints_share_rate_limit_bucket(client, django_user_model) -> None:
    cache.clear()
    user = django_user_model.objects.create_user(username="sec_rl_jail_shared", password="pass12345")
    ensure_manor(user)
    client.force_login(user)
    html_url = reverse("gameplay:recruit_prisoner_view", kwargs={"prisoner_id": 999999})
    api_url = reverse("gameplay:recruit_prisoner_api", kwargs={"prisoner_id": 999999})

    for _ in range(5):
        assert client.post(html_url).status_code == 302
    for _ in range(5):
        assert client.post(api_url).status_code in {400, 404}

    # 第 11 次无论走 JSON API 还是 HTML 表单均触发同一桶限流
    assert client.post(api_url).status_code == 429
    assert client.post(html_url, HTTP_ACCEPT="application/json").status_code == 429


def test_newly_hardened_mutation_views_enforce_rate_limits(client, django_user_model) -> None:
    cache.clear()
    user = django_user_model.objects.create_user(username="sec_rl_mutations", password="pass12345")
    ensure_manor(user)
    client.force_login(user)

    rename_url = reverse("gameplay:rename_manor")
    for _ in range(10):
        resp = client.post(rename_url, {"new_name": ""}, HTTP_ACCEPT="application/json")
        assert resp.status_code != 429
    assert client.post(rename_url, {"new_name": ""}, HTTP_ACCEPT="application/json").status_code == 429

    pay_all_url = reverse("guests:pay_all_salaries")
    for _ in range(10):
        resp = client.post(pay_all_url, HTTP_ACCEPT="application/json")
        assert resp.status_code != 429
    assert client.post(pay_all_url, HTTP_ACCEPT="application/json").status_code == 429

    building = user.manor.buildings.first()
    assert building is not None
    upgrade_url = reverse("gameplay:upgrade_building", kwargs={"pk": building.pk})
    for _ in range(20):
        resp = client.post(upgrade_url, HTTP_ACCEPT="application/json")
        assert resp.status_code != 429
    assert client.post(upgrade_url, HTTP_ACCEPT="application/json").status_code == 429
