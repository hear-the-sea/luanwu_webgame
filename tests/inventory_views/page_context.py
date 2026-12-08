import pytest
from django.urls import reverse
from django.utils import timezone

from gameplay.models import Building, BuildingType, InventoryItem, ItemTemplate
from guests.models import (
    Guest,
    GuestArchetype,
    GuestRarity,
    GuestRecruitment,
    GuestStatus,
    GuestTemplate,
    RecruitmentCandidate,
    RecruitmentPool,
    WorldUniqueGuest,
)
from guests.services.world_unique import WORLD_UNIQUE_LUBU_SCROLL_ITEM_KEY, WORLD_UNIQUE_LUBU_TEMPLATE_KEY


@pytest.mark.django_db
class TestInventoryPageContext:
    def test_warehouse_page(self, manor_with_user):
        _manor, client = manor_with_user
        response = client.get(reverse("gameplay:warehouse"))
        assert response.status_code == 200
        assert "inventory_items" in response.context
        assert "仓库容量" not in response.content.decode("utf-8")

    def test_warehouse_treasury_tab(self, manor_with_user):
        _manor, client = manor_with_user
        response = client.get(reverse("gameplay:warehouse") + "?tab=treasury")
        assert response.status_code == 200
        assert response.context["current_tab"] == "treasury"

    def test_target_items_open_a_shared_target_manor_modal(self, manor_with_user):
        manor, client = manor_with_user
        actions = (
            "occupy_target_guest",
            "steal_target_item",
            "injure_target_guest",
            "transfer_target_grain",
            "transfer_target_silver",
            "sheep_wrath_target",
        )
        for index, action in enumerate(actions):
            template = ItemTemplate.objects.create(
                key=f"target_modal_item_{index}",
                name=f"目标道具{index}",
                effect_type=ItemTemplate.EffectType.TOOL,
                effect_payload={"action": action},
                is_usable=True,
            )
            InventoryItem.objects.create(manor=manor, template=template, quantity=1)

        response = client.get(reverse("gameplay:warehouse"))

        assert response.status_code == 200
        body = response.content.decode("utf-8")
        assert body.count("js-open-target-item-modal") == len(actions)
        assert body.count('id="target-item-use-form"') == 1
        assert body.count('id="target-manor-search"') == 1
        assert 'id="target-manor-search-' not in body
        assert "搜索并选择要使用道具的庄园" in body

    def test_treasury_tab_reports_over_capacity_without_negative_remaining(self, manor_with_user):
        manor, client = manor_with_user
        treasury_type = BuildingType.objects.get(key="treasury")
        treasury = Building.objects.get(manor=manor, building_type=treasury_type)
        treasury.level = 1
        treasury.save(update_fields=["level"])
        template = ItemTemplate.objects.create(
            key="over_capacity_display_item",
            name="超额展示物品",
            storage_space=300,
        )
        InventoryItem.objects.create(
            manor=manor,
            template=template,
            quantity=2,
            storage_location=InventoryItem.StorageLocation.TREASURY,
        )

        response = client.get(reverse("gameplay:warehouse") + "?tab=treasury")

        assert response.status_code == 200
        assert response.context["treasury_remaining"] == 0
        assert response.context["treasury_over_capacity"] == 100
        assert response.context["treasury_usage_percent"] == 100
        body = response.content.decode("utf-8")
        assert "藏宝阁容量" in body
        assert "已超出 100 空间" in body
        assert "剩余 -100" not in body
        assert 'style="width: 100%;"' in body

    def test_warehouse_page_reads_grain_item_as_the_authoritative_quantity(self, manor_with_user):
        manor, client = manor_with_user
        grain_template, _ = ItemTemplate.objects.get_or_create(
            key="grain",
            defaults={"name": "粮食"},
        )
        if not grain_template.name:
            grain_template.name = "粮食"
            grain_template.save(update_fields=["name"])

        manor.grain = 999
        manor.resource_updated_at = timezone.now()
        manor.save(update_fields=["grain", "resource_updated_at"])
        warehouse_grain, _created = InventoryItem.objects.update_or_create(
            manor=manor,
            template=grain_template,
            storage_location=InventoryItem.StorageLocation.WAREHOUSE,
            defaults={"quantity": 777},
        )

        response = client.get(reverse("gameplay:warehouse"))
        assert response.status_code == 200

        warehouse_grain.refresh_from_db()
        assert warehouse_grain.quantity == 777
        projected_entry = next(
            (entry for entry in response.context["inventory_items"] if entry.template.key == "grain"),
            None,
        )
        assert projected_entry is not None
        assert projected_entry.display_quantity == 777
        assert response.context["warehouse_grain_quantity"] == 777
        assert "实时产出待后台同步" not in response.content.decode("utf-8")

    def test_warehouse_page_renders_soul_fusion_requirements_for_current_item(self, manor_with_user):
        manor, client = manor_with_user
        guest_template = GuestTemplate.objects.create(
            key="view_soul_fusion_guest",
            name="魂器候选门客",
            rarity=GuestRarity.BLUE,
            archetype=GuestArchetype.CIVIL,
            base_attack=100,
            base_intellect=140,
            base_defense=90,
            base_agility=95,
            base_luck=70,
            base_hp=1200,
            default_gender="male",
            default_morality=60,
        )
        guest = Guest.objects.create(
            manor=manor,
            template=guest_template,
            status=GuestStatus.IDLE,
            level=66,
        )
        soul_container = ItemTemplate.objects.create(
            key="view_soul_fusion_container",
            name="蓝魂容器",
            effect_type=ItemTemplate.EffectType.TOOL,
            is_usable=True,
            effect_payload={
                "action": "soul_fusion",
                "min_level": 60,
                "allowed_rarities": ["blue", "purple"],
            },
        )
        InventoryItem.objects.create(
            manor=manor,
            template=soul_container,
            quantity=1,
            storage_location=InventoryItem.StorageLocation.WAREHOUSE,
        )

        response = client.get(reverse("gameplay:warehouse"))

        assert response.status_code == 200
        body = response.content.decode("utf-8")
        assert 'data-soul-fusion-min-level="60"' in body
        assert 'data-soul-fusion-rarities="blue,purple"' in body
        assert f'data-guest-id="{guest.id}"' in body
        assert 'data-guest-level="66"' in body
        assert 'data-guest-rarity="blue"' in body

    def test_warehouse_page_renders_guest_disguise_avatar_choices(self, manor_with_user, monkeypatch):
        manor, client = manor_with_user
        guest_template = GuestTemplate.objects.create(
            key="view_guest_avatar_disguise_guest",
            name="易容候选门客",
            rarity=GuestRarity.BLUE,
            archetype=GuestArchetype.CIVIL,
        )
        guest = Guest.objects.create(manor=manor, template=guest_template, status=GuestStatus.IDLE, level=12)
        card_template = ItemTemplate.objects.create(
            key="view_guest_avatar_disguise_card",
            name="门客易容卡",
            effect_type=ItemTemplate.EffectType.TOOL,
            is_usable=True,
            effect_payload={"action": "disguise_guest_avatar"},
        )
        InventoryItem.objects.create(manor=manor, template=card_template, quantity=1)
        monkeypatch.setattr(
            "gameplay.selectors.warehouse.get_guest_disguise_avatar_options",
            lambda: [{"key": "duck_wen_male1.png", "label": "鸭·男1", "url": "/media/duck.webp"}],
        )

        response = client.get(reverse("gameplay:warehouse"))

        assert response.status_code == 200
        body = response.content.decode("utf-8")
        assert 'data-action-type="avatar_disguise"' in body
        assert f'data-guest-id="{guest.id}"' in body
        assert 'data-avatar-key="duck_wen_male1.png"' in body
        assert "/media/duck.webp" in body
        assert 'aria-label="门客形象选项1"' in body
        assert "鸭·男1" not in body
        assert 'class="tw-avatar-option-label"' not in body

    def test_warehouse_page_loads_external_page_script_without_inline_handlers(self, manor_with_user):
        _manor, client = manor_with_user

        response = client.get(reverse("gameplay:warehouse"))

        assert response.status_code == 200
        body = response.content.decode("utf-8")
        assert "js/game_http.js" in body
        assert "js/warehouse-target-modal.js" in body
        assert "js/warehouse-page.js" in body
        assert body.index("js/game_http.js") < body.index("js/warehouse-target-modal.js")
        assert body.index("js/warehouse-target-modal.js") < body.index("js/warehouse-page.js")
        assert "const warehouseModalState" not in body
        assert "onclick=" not in body
        assert "onchange=" not in body

    def test_warehouse_page_renders_confirm_metadata_for_repeatable_guest_scroll(self, manor_with_user):
        manor, client = manor_with_user
        scroll_template = ItemTemplate.objects.create(
            key="view_edward_blue_guest_scroll",
            name="蓝色爱德华召唤卷轴",
            effect_type=ItemTemplate.EffectType.TOOL,
            is_usable=True,
            effect_payload={
                "action": "summon_guest",
                "required_items": {"gold_bar": 50},
                "confirm_title": "使用确认",
                "confirm_text": "确认使用「蓝色爱德华召唤卷轴」？将消耗 50 根金条，并获得 1 名蓝色门客「爱德华」。",
                "confirm_ok_text": "确认使用",
                "choices": [{"template_key": "orig_edward_blue", "weight": 100}],
            },
        )
        InventoryItem.objects.create(
            manor=manor,
            template=scroll_template,
            quantity=1,
            storage_location=InventoryItem.StorageLocation.WAREHOUSE,
        )

        response = client.get(reverse("gameplay:warehouse"))

        assert response.status_code == 200
        body = response.content.decode("utf-8")
        assert 'data-confirm-title="使用确认"' in body
        assert 'data-confirm-ok-text="确认使用"' in body
        assert "爱德华召唤卷轴" in body
        assert "消耗 50 根金条" in body

    def test_warehouse_page_keeps_lubu_status_only_in_use_confirmation_metadata(self, manor_with_user):
        manor, client = manor_with_user
        lubu_template = GuestTemplate.objects.create(
            key=WORLD_UNIQUE_LUBU_TEMPLATE_KEY,
            name="吕布",
            rarity=GuestRarity.ORANGE,
            archetype=GuestArchetype.MILITARY,
            is_world_unique=True,
            recruitable=False,
        )
        WorldUniqueGuest.objects.create(template=lubu_template, status=WorldUniqueGuest.Status.WILD)
        scroll_template = ItemTemplate.objects.create(
            key=WORLD_UNIQUE_LUBU_SCROLL_ITEM_KEY,
            name="吕布招募卷轴",
            effect_type=ItemTemplate.EffectType.TOOL,
            is_usable=True,
            effect_payload={
                "action": "summon_guest",
                "choices": [{"template_key": WORLD_UNIQUE_LUBU_TEMPLATE_KEY, "weight": 100}],
            },
        )
        InventoryItem.objects.create(
            manor=manor,
            template=scroll_template,
            quantity=1,
            storage_location=InventoryItem.StorageLocation.WAREHOUSE,
        )

        response = client.get(reverse("gameplay:warehouse"))

        assert response.status_code == 200
        body = response.content.decode("utf-8")
        assert 'data-world-unique-guest-name="吕布"' in body
        assert 'data-world-unique-status-summary="在野"' in body
        assert "吕布状态" not in body

    def test_warehouse_page_shows_exact_resource_pack_reward(self, manor_with_user):
        manor, client = manor_with_user
        template = ItemTemplate.objects.create(
            key="view_resource_pack_reward_summary",
            name="银两测试包",
            effect_type=ItemTemplate.EffectType.RESOURCE_PACK,
            is_usable=True,
            effect_payload={"silver": 1234},
        )
        InventoryItem.objects.create(
            manor=manor,
            template=template,
            quantity=1,
            storage_location=InventoryItem.StorageLocation.WAREHOUSE,
        )

        response = client.get(reverse("gameplay:warehouse"))

        assert response.status_code == 200
        body = response.content.decode("utf-8")
        assert "使用获得" in body
        assert "银两 +1234" in body

    def test_warehouse_page_shows_device_troop_bonus(self, manor_with_user):
        manor, client = manor_with_user
        template = ItemTemplate.objects.create(
            key="view_warehouse_device_troop_bonus",
            name="机械猫测试",
            effect_type="equip_device",
            rarity="blue",
            effect_payload={
                "force": 25,
                "troop_stat_bonus": {"gong": {"hp_pct": 0.01}},
            },
        )
        InventoryItem.objects.create(
            manor=manor,
            template=template,
            quantity=1,
            storage_location=InventoryItem.StorageLocation.WAREHOUSE,
        )

        response = client.get(reverse("gameplay:warehouse"))

        assert response.status_code == 200
        body = response.content.decode("utf-8")
        assert "护院加成" in body
        assert "弓系生命+1%" in body

    def test_recruitment_hall_page(self, manor_with_user):
        _manor, client = manor_with_user
        response = client.get(reverse("gameplay:recruitment_hall"))
        assert response.status_code == 200
        assert "pools" in response.context
        assert "candidates_payload" in response.context
        assert "candidate_count" in response.context
        assert "guests" not in response.context
        assert "capacity" not in response.context
        assert "available_gears" not in response.context

    def test_recruitment_hall_page_loads_external_page_script_without_inline_logic(self, manor_with_user):
        _manor, client = manor_with_user

        response = client.get(reverse("gameplay:recruitment_hall"))

        assert response.status_code == 200
        body = response.content.decode("utf-8")
        assert "js/recruitment-hall.js" in body
        assert "const CHUNK_SIZE" not in body

    def test_recruitment_hall_candidate_header_does_not_render_select_all(self, manor_with_user):
        manor, client = manor_with_user
        pool = RecruitmentPool.objects.create(
            key=f"header_select_all_pool_{manor.id}",
            name="候选卡池",
            cooldown_seconds=60,
            draw_count=1,
        )
        template = GuestTemplate.objects.create(
            key=f"header_select_all_guest_{manor.id}",
            name="候选门客",
            rarity=GuestRarity.GRAY,
            archetype=GuestArchetype.CIVIL,
        )
        RecruitmentCandidate.objects.create(
            manor=manor,
            pool=pool,
            template=template,
            display_name="候选门客",
            rarity=GuestRarity.GRAY,
            archetype=GuestArchetype.CIVIL,
        )

        response = client.get(reverse("gameplay:recruitment_hall"))

        assert response.status_code == 200
        body = response.content.decode("utf-8")
        assert 'id="candidate-select-all-top"' not in body

    def test_recruitment_hall_pool_images_use_uncropped_display_class(self, manor_with_user):
        _manor, client = manor_with_user
        RecruitmentPool.objects.update_or_create(
            key="cunmu",
            defaults={
                "name": "村募",
                "description": "地方招募",
                "cooldown_seconds": 60,
                "tier": RecruitmentPool.Tier.CUNMU,
            },
        )

        response = client.get(reverse("gameplay:recruitment_hall"))

        assert response.status_code == 200
        body = response.content.decode("utf-8")
        assert "recruit-pool-image" in body
        assert "pool-img-container" in body
        assert 'class="w-full h-full object-cover"' not in body

    def test_recruitment_hall_pool_images_keep_desktop_left_rail_layout(self, manor_with_user):
        _manor, client = manor_with_user

        response = client.get(reverse("gameplay:recruitment_hall"))

        assert response.status_code == 200
        body = response.content.decode("utf-8")
        assert "padding-left: 13.5rem" in body
        assert "min-height: 11.6rem" in body
        assert "border-right: 1px solid #e5e7eb" in body

    def test_recruitment_hall_pool_images_do_not_use_padded_backdrop(self, manor_with_user):
        _manor, client = manor_with_user

        response = client.get(reverse("gameplay:recruitment_hall"))

        assert response.status_code == 200
        body = response.content.decode("utf-8")
        assert "padding: 0.4rem" not in body
        assert "linear-gradient(180deg, #f8fafc 0%, #eef2f7 100%)" not in body
        assert "object-fit: cover" in body

    def test_recruitment_hall_pool_grid_uses_two_desktop_columns(self, manor_with_user):
        _manor, client = manor_with_user

        response = client.get(reverse("gameplay:recruitment_hall"))

        assert response.status_code == 200
        body = response.content.decode("utf-8")
        assert "grid-cols-1 md:grid-cols-2" in body
        assert "lg:grid-cols-3" not in body
        assert "xl:grid-cols-4" not in body

    def test_recruitment_hall_page_active_recruitment_has_refresh_endpoint(self, manor_with_user):
        manor, client = manor_with_user
        pool = RecruitmentPool.objects.create(
            key=f"hall_refresh_pool_{manor.id}",
            name="候选卡池",
            cooldown_seconds=60,
            draw_count=2,
        )
        GuestRecruitment.objects.create(
            manor=manor,
            pool=pool,
            cost={},
            draw_count=2,
            duration_seconds=60,
            status=GuestRecruitment.Status.PENDING,
            complete_at=timezone.now() + timezone.timedelta(minutes=1),
        )

        response = client.get(reverse("gameplay:recruitment_hall"))

        assert response.status_code == 200
        body = response.content.decode("utf-8")
        assert 'data-refresh="1"' in body
        assert reverse("gameplay:refresh_recruitment_hall_api") in body
        assert 'data-refresh-method="post"' in body

    def test_recruitment_hall_page_syncs_resources_before_loading_context(self, manor_with_user, monkeypatch):
        manor, client = manor_with_user
        calls = {"sync": 0, "context": 0}

        def _fake_sync(*_args, **_kwargs):
            calls["sync"] += 1

        def _fake_context(*_args, **_kwargs):
            calls["context"] += 1
            return {
                "manor": manor,
                "pools": [],
                "candidates_payload": [],
                "candidate_count": 0,
                "records": [],
                "magnifying_glass_items": [],
            }

        monkeypatch.setattr("gameplay.views.inventory.project_resource_production_for_read", _fake_sync)
        monkeypatch.setattr("gameplay.views.inventory.get_recruitment_hall_context", _fake_context)

        response = client.get(reverse("gameplay:recruitment_hall"))
        assert response.status_code == 200
        assert calls == {"sync": 1, "context": 1}
