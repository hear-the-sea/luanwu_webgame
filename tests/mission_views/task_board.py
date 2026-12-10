from __future__ import annotations

import re
from datetime import date, timedelta
from io import BytesIO

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import DatabaseError, connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone
from PIL import Image

from battle.models import TroopTemplate
from gameplay.models import InventoryItem, ItemTemplate, MissionExtraAttempt, MissionRun, MissionTemplate, PlayerTroop
from guests.models import Guest, GuestStatus, GuestTemplate, WorldUniqueGuest


def _png_upload(name: str, color: str) -> SimpleUploadedFile:
    buffer = BytesIO()
    Image.new("RGB", (1, 1), color).save(buffer, format="PNG")
    return SimpleUploadedFile(name, buffer.getvalue(), content_type="image/png")


@pytest.mark.django_db
class TestTaskBoardPage:
    def test_task_board_page(self, manor_with_user):
        _manor, client = manor_with_user
        response = client.get(reverse("gameplay:tasks"))
        assert response.status_code == 200
        assert "missions" in response.context

    def test_personal_guild_mission_uses_separate_tab_and_weekly_gate(self, manor_with_user):
        manor, client = manor_with_user
        mission, _ = MissionTemplate.objects.update_or_create(
            key="guild_personal_zhenlong_qipu",
            defaults={
                "name": "白蛇盗仙草",
                "difficulty": MissionTemplate.Difficulty.JUNIOR,
                "guest_only": True,
                "enemy_guests": [{"key": "task_legend_crane_attendant", "label": "鹤童"}],
                "drop_table": {
                    "guild_contribution": 100,
                    "red_ruby": {"chance": 0.1, "count": {"min": 1, "max": 2}},
                },
                "daily_limit": 10,
                "mission_card_daily_limit": 0,
            },
        )

        response = client.get(reverse("gameplay:tasks") + f"?mission={mission.key}")

        assert response.status_code == 200
        assert response.context["active_tab"] == "guild"
        assert response.context["selected_is_guild_mission"] is True
        assert response.context["selected_guild_has_membership"] is False
        assert all(item["mission"].key != mission.key for item in response.context["mission_data"])
        assert 'data-tab="guild"' in response.content.decode("utf-8")
        assert "加入帮会后参加" in response.content.decode("utf-8")

    def test_task_board_page_loads_external_page_script_without_inline_logic(self, manor_with_user):
        _manor, client = manor_with_user

        response = client.get(reverse("gameplay:tasks"))

        assert response.status_code == 200
        body = response.content.decode("utf-8")
        assert "js/dashboard.js" in body
        assert "js/tasks-page.js" in body
        assert "const maxSquadSize" not in body

    def test_task_board_hides_active_runs_summary(self, manor_with_user):
        manor, client = manor_with_user
        mission = MissionTemplate.objects.create(
            key="task_board_active_run",
            name="进行中任务",
            difficulty=MissionTemplate.Difficulty.JUNIOR,
            daily_limit=3,
        )
        run = MissionRun.objects.create(
            manor=manor,
            mission=mission,
            status=MissionRun.Status.ACTIVE,
            travel_time=300,
            return_at=timezone.now() + timedelta(minutes=10),
        )

        response = client.get(reverse("gameplay:tasks"))

        assert response.status_code == 200
        body = response.content.decode("utf-8")
        refresh_url = reverse("gameplay:refresh_mission_runs_api")
        assert "当前出征" not in body
        assert "出征：进行中任务" not in body
        assert "防守：进行中任务" not in body
        assert f'data-refresh-url="{refresh_url}"' not in body
        assert 'data-refresh-method="post"' not in body
        assert reverse("gameplay:mission_retreat", kwargs={"pk": run.pk}) not in body

    def test_task_board_tolerates_resource_sync_error(self, manor_with_user, monkeypatch):
        _manor, client = manor_with_user
        monkeypatch.setattr(
            "gameplay.views.mission_page_context.project_manor_activity_for_read",
            lambda *_args, **_kwargs: (_ for _ in ()).throw(DatabaseError("sync failed")),
        )

        response = client.get(reverse("gameplay:tasks"))
        assert response.status_code == 200
        assert "missions" in response.context

    def test_task_board_with_mission_selected(self, manor_with_user):
        _manor, client = manor_with_user
        response = client.get(reverse("gameplay:tasks") + "?mission=huashan_lunjian")
        assert response.status_code == 200

    @pytest.mark.parametrize("use_original_avatar", [False, True])
    def test_task_board_detail_query_count_does_not_grow_per_guest(self, manor_with_user, use_original_avatar):
        manor, client = manor_with_user
        mission = MissionTemplate.objects.create(
            key="task_board_query_count",
            name="任务详情查询测试",
            difficulty=MissionTemplate.Difficulty.JUNIOR,
            daily_limit=3,
        )
        template = GuestTemplate.objects.create(
            key="task_board_query_guest",
            name="任务详情门客",
            archetype="civil",
            rarity="gray",
        )
        avatar_fields = {
            "use_original_avatar": use_original_avatar,
            "original_avatar_asset_key": "guests/task-board-original.webp" if use_original_avatar else None,
        }
        Guest.objects.create(manor=manor, template=template, status=GuestStatus.IDLE, **avatar_fields)
        url = reverse("gameplay:tasks") + f"?mission={mission.key}"

        client.get(url)  # Warm process-level template and configuration caches.
        with CaptureQueriesContext(connection) as one_guest_queries:
            client.get(url)

        for _ in range(6):
            Guest.objects.create(manor=manor, template=template, status=GuestStatus.IDLE, **avatar_fields)
        with CaptureQueriesContext(connection) as seven_guest_queries:
            response = client.get(url)

        assert response.status_code == 200
        assert response.content.decode("utf-8").count('name="guest_ids"') == 7

        def select_count(queries):
            return sum(query["sql"].lstrip().upper().startswith("SELECT") for query in queries)

        assert select_count(seven_guest_queries) - select_count(one_guest_queries) <= 2

    def test_task_board_renders_squad_actions_and_troop_buttons_for_offense(self, manor_with_user):
        manor, client = manor_with_user
        mission = MissionTemplate.objects.create(
            key="task_board_loadout_controls",
            name="编队测试任务",
            difficulty=MissionTemplate.Difficulty.JUNIOR,
            daily_limit=3,
        )
        guest_template = GuestTemplate.objects.create(
            key="task_board_loadout_guest",
            name="编队测试门客",
            archetype="military",
            rarity="gray",
        )
        guest = Guest.objects.create(
            manor=manor,
            template=guest_template,
            status=GuestStatus.IDLE,
            troop_capacity_bonus=25,
        )
        troop_template = TroopTemplate.objects.create(key="task_board_guard", name="编队测试护院")
        PlayerTroop.objects.create(manor=manor, troop_template=troop_template, count=40)

        response = client.get(reverse("gameplay:tasks") + f"?mission={mission.key}")

        assert response.status_code == 200
        body = response.content.decode("utf-8")
        assert "data-task-select-all" in body
        assert "data-task-clear-guests" in body
        assert f'data-troop-capacity="{guest.troop_capacity}"' in body
        assert "data-task-one-each-troops" in body
        assert "data-task-clear-troops" in body
        assert body.index("data-task-one-each-troops") < body.index("data-task-clear-troops")
        assert "data-task-quick-launch" not in body
        assert "快速出征" not in body
        assert 'data-task-adjust="-10"' in body
        assert 'data-task-fill="task_board_guard"' in body
        assert 'name="troop_task_board_guard"' in body

        mission.guest_only = True
        mission.save(update_fields=["guest_only"])
        guest_only_body = client.get(reverse("gameplay:tasks") + f"?mission={mission.key}").content.decode("utf-8")
        assert "data-task-select-all" in guest_only_body
        assert "data-task-one-each-troops" not in guest_only_body
        assert "data-task-quick-launch" not in guest_only_body
        assert "data-task-adjust" not in guest_only_body

    def test_task_board_shows_lubu_status_only_on_baimenlou_detail(self, manor_with_user, monkeypatch):
        _manor, client = manor_with_user
        monkeypatch.setattr(
            "gameplay.views.mission_page_context.get_world_unique_guest_status",
            lambda: {"summary": "在野", "is_available": True},
        )
        MissionTemplate.objects.create(
            key="baimenlou_mingyun_jueze",
            name="白门楼命运抉择",
            difficulty=MissionTemplate.Difficulty.ADVANCED,
            daily_limit=1,
        )

        baimenlou_response = client.get(reverse("gameplay:tasks") + "?mission=baimenlou_mingyun_jueze")

        assert baimenlou_response.status_code == 200
        assert baimenlou_response.context["world_unique_guest_status"]["summary"] == "在野"
        assert "吕布状态" in baimenlou_response.content.decode("utf-8")

        other_mission = MissionTemplate.objects.create(
            key="task_board_without_lubu_status",
            name="普通任务详情",
            difficulty=MissionTemplate.Difficulty.ADVANCED,
            daily_limit=1,
        )
        other_response = client.get(reverse("gameplay:tasks") + f"?mission={other_mission.key}")

        assert other_response.status_code == 200
        assert other_response.context["world_unique_guest_status"] is None
        assert "吕布状态" not in other_response.content.decode("utf-8")

    @pytest.mark.parametrize("owned_index", [0, 1])
    def test_zhuolu_shows_both_unique_guests_and_refreshes_ownership(self, manor_with_user, owned_index):
        manor, client = manor_with_user
        mission, _ = MissionTemplate.objects.update_or_create(
            key="zhuolu_zhongyuan",
            defaults={"name": "逐鹿中原", "difficulty": MissionTemplate.Difficulty.ADVANCED, "daily_limit": 1},
        )
        templates = []
        for key, name in (("hero_yang_zheng_purple", "杨铮"), ("hero_di_qinglin", "狄青麟")):
            template, _ = GuestTemplate.objects.update_or_create(
                key=key, defaults={"name": name, "rarity": "purple", "is_world_unique": True}
            )
            WorldUniqueGuest.objects.update_or_create(
                template=template, defaults={"status": "wild", "owner_manor": None, "owner_guest": None}
            )
            templates.append(template)
        state_count = WorldUniqueGuest.objects.count()
        url = reverse("gameplay:tasks") + f"?mission={mission.key}"
        response = client.get(url)
        assert response.status_code == 200
        statuses = response.context["chiyou_unique_guest_statuses"]
        assert [(s["guest_name"], s["summary"]) for s in statuses] == [("杨铮", "在野"), ("狄青麟", "在野")]
        body = response.content.decode("utf-8")
        assert "杨铮状态" in body and "狄青麟状态" in body
        assert body.count("当前在野，可消耗100张蚩尤卡选择招募") == 2
        assert "吕布状态" not in body
        assert WorldUniqueGuest.objects.count() == state_count

        owned_template = templates[owned_index]
        guest = Guest.objects.create(manor=manor, template=owned_template)
        WorldUniqueGuest.objects.filter(template=owned_template).update(
            status="serving", owner_manor=manor, owner_guest=guest
        )
        response = client.get(url)
        statuses = response.context["chiyou_unique_guest_statuses"]
        assert statuses[owned_index]["is_available"] is False
        assert statuses[owned_index]["owner_name"] == manor.display_name
        assert statuses[1 - owned_index]["summary"] == "在野"
        body = response.content.decode("utf-8")
        assert f"{owned_template.name}已仕官，当前不可招募" in body
        assert manor.display_name in body
        assert manor.location_display in body
        assert body.count("当前在野，可消耗100张蚩尤卡选择招募") == 1

        other, _ = MissionTemplate.objects.update_or_create(
            key="task_board_without_chiyou_status",
            defaults={"name": "其它任务", "difficulty": MissionTemplate.Difficulty.ADVANCED, "daily_limit": 1},
        )
        response = client.get(reverse("gameplay:tasks") + f"?mission={other.key}")
        assert response.context["chiyou_unique_guest_statuses"] == []
        body = response.content.decode("utf-8")
        assert "杨铮状态" not in body and "狄青麟状态" not in body

    def test_task_board_renders_mission_card_confirmation_metadata(self, manor_with_user):
        manor, client = manor_with_user
        mission = MissionTemplate.objects.create(
            key=f"task_board_card_confirm_{manor.id}",
            name="任务卡确认任务",
            difficulty=MissionTemplate.Difficulty.JUNIOR,
            daily_limit=3,
        )
        card_template, _ = ItemTemplate.objects.get_or_create(
            key="mission_card",
            defaults={"name": "任务卡", "effect_type": ItemTemplate.EffectType.TOOL},
        )
        InventoryItem.objects.update_or_create(
            manor=manor,
            template=card_template,
            storage_location=InventoryItem.StorageLocation.WAREHOUSE,
            defaults={"quantity": 3},
        )
        MissionExtraAttempt.objects.create(
            manor=manor,
            mission=mission,
            date=timezone.localdate(),
            extra_count=2,
        )

        response = client.get(reverse("gameplay:tasks") + f"?mission={mission.key}")

        assert response.status_code == 200
        assert response.context["selected_mission_card_uses"] == 2
        assert response.context["mission_card_daily_limit"] == 5
        body = response.content.decode("utf-8")
        assert "任务卡 2 / 5" in body
        assert 'class="inline js-mission-card-form"' in body
        assert 'data-mission-name="任务卡确认任务"' in body
        assert 'data-card-count="3"' in body
        assert 'data-used-count="2"' in body
        assert 'data-daily-limit="5"' in body

    def test_task_board_disables_mission_card_button_at_daily_limit(self, manor_with_user):
        manor, client = manor_with_user
        mission = MissionTemplate.objects.create(
            key=f"task_board_card_limit_{manor.id}",
            name="任务卡满额任务",
            difficulty=MissionTemplate.Difficulty.JUNIOR,
            daily_limit=3,
        )
        card_template, _ = ItemTemplate.objects.get_or_create(
            key="mission_card",
            defaults={"name": "任务卡", "effect_type": ItemTemplate.EffectType.TOOL},
        )
        InventoryItem.objects.update_or_create(
            manor=manor,
            template=card_template,
            storage_location=InventoryItem.StorageLocation.WAREHOUSE,
            defaults={"quantity": 1},
        )
        MissionExtraAttempt.objects.create(
            manor=manor,
            mission=mission,
            date=timezone.localdate(),
            extra_count=5,
        )

        response = client.get(reverse("gameplay:tasks") + f"?mission={mission.key}")

        assert response.status_code == 200
        body = response.content.decode("utf-8")
        assert "任务卡 5 / 5" in body
        assert re.search(r'class="tw-btn-add"[^>]+disabled', body)
        assert "该任务今日最多使用5张任务卡" in body

    def test_task_board_hides_mission_card_form_when_mission_disables_cards(self, manor_with_user):
        manor, client = manor_with_user
        mission = MissionTemplate.objects.create(
            key=f"task_board_card_disabled_{manor.id}",
            name="禁用任务卡任务",
            difficulty=MissionTemplate.Difficulty.JUNIOR,
            daily_limit=1,
            mission_card_daily_limit=0,
        )
        card_template, _ = ItemTemplate.objects.get_or_create(
            key="mission_card",
            defaults={"name": "任务卡", "effect_type": ItemTemplate.EffectType.TOOL},
        )
        InventoryItem.objects.update_or_create(
            manor=manor,
            template=card_template,
            storage_location=InventoryItem.StorageLocation.WAREHOUSE,
            defaults={"quantity": 3},
        )

        response = client.get(reverse("gameplay:tasks") + f"?mission={mission.key}")

        assert response.status_code == 200
        assert response.context["mission_card_daily_limit"] == 0
        assert response.context["selected_daily_limit"] == 1
        body = response.content.decode("utf-8")
        assert "本任务不可使用任务卡" in body
        assert "js-mission-card-form" not in body

    def test_task_board_renders_silver_and_non_silver_drops_as_drop_icons(self, manor_with_user, settings, tmp_path):
        _manor, client = manor_with_user
        settings.MEDIA_ROOT = tmp_path
        image_item = ItemTemplate.objects.create(
            key="task_board_drop_icon_image",
            name="图标物品",
            image=_png_upload("drop-icon.png", "red"),
            rarity="blue",
        )
        placeholder_item = ItemTemplate.objects.create(
            key="task_board_drop_icon_placeholder",
            name="占位物品",
            rarity="green",
        )
        mission = MissionTemplate.objects.create(
            key="task_board_drop_icon_mission",
            name="掉落图标任务",
            difficulty=MissionTemplate.Difficulty.JUNIOR,
            drop_table={
                "silver": 500,
                image_item.key: 2,
                placeholder_item.key: 0.25,
            },
        )

        response = client.get(reverse("gameplay:tasks") + f"?mission={mission.key}")

        assert response.status_code == 200
        body = response.content.decode("utf-8")
        assert image_item.image.name.endswith(".webp")
        assert image_item.image.url in body
        assert 'src="/static/items/guild_silver_boost_card.png"' in body
        assert 'class="tw-drop-icon rarity-blue"' in body
        assert '<span class="tw-drop-count">×2</span>' in body
        assert '<span class="tw-drop-placeholder" aria-hidden="true">占</span>' in body
        assert 'aria-label="银两 ×500"' in body

    def test_task_board_renders_choice_pool_items_as_individual_drop_icons(self, manor_with_user, settings, tmp_path):
        _manor, client = manor_with_user
        settings.MEDIA_ROOT = tmp_path
        helmet = ItemTemplate.objects.create(
            key="task_board_choice_pool_helmet",
            name="青龙盔图纸",
            image=_png_upload("qinglong-helmet.png", "blue"),
            rarity="blue",
        )
        armor = ItemTemplate.objects.create(
            key="task_board_choice_pool_armor",
            name="青龙甲图纸",
            image=_png_upload("qinglong-armor.png", "green"),
            rarity="blue",
        )
        mission = MissionTemplate.objects.create(
            key="task_board_choice_pool_icons",
            name="选择池图标任务",
            difficulty=MissionTemplate.Difficulty.INTERMEDIATE,
            drop_table={
                "blueprint_top_blue": {
                    "chance": 0.45,
                    "choices": [helmet.key, armor.key],
                }
            },
        )

        response = client.get(reverse("gameplay:tasks") + f"?mission={mission.key}")

        assert response.status_code == 200
        body = response.content.decode("utf-8")
        assert helmet.image.name.endswith(".webp")
        assert armor.image.name.endswith(".webp")
        assert helmet.image.url in body
        assert armor.image.url in body
        for label in ("青龙盔图纸 ×1", "青龙甲图纸 ×1"):
            assert f'<button type="button" class="tw-drop-entry tw-item-cell" aria-label="{label}">' in body
            assert f'<span class="tw-tooltip-header rarity-blue">{label}</span>' in body
        assert "青龙盔图纸/青龙甲图纸" not in body

    def test_task_board_displays_fixed_and_probability_drops_in_one_preview_grid(self, manor_with_user):
        _manor, client = manor_with_user
        probability_item = ItemTemplate.objects.create(
            key="task_board_probability_preview_item",
            name="概率预览物品",
            rarity="green",
        )
        mission = MissionTemplate.objects.create(
            key="task_board_combined_drop_preview",
            name="合并掉落预览任务",
            difficulty=MissionTemplate.Difficulty.JUNIOR,
            drop_table={"silver": 500},
            probability_drop_table={probability_item.key: 1},
        )

        response = client.get(reverse("gameplay:tasks") + f"?mission={mission.key}")

        assert response.status_code == 200
        body = response.content.decode("utf-8")
        assert 'src="/static/items/guild_silver_boost_card.png"' in body
        assert 'aria-label="银两 ×500"' in body
        assert '<button type="button" class="tw-drop-entry tw-item-cell" aria-label="概率预览物品 ×1">' in body
        assert '<span class="tw-tooltip-header rarity-green">概率预览物品 ×1</span>' in body
        assert "概率掉落：" not in body
        assert body.count('class="tw-drop-grid"') == 1

    def test_task_board_empty_fixed_drops_keeps_heading_without_unconfigured_copy(self, manor_with_user):
        _manor, client = manor_with_user
        mission = MissionTemplate.objects.create(
            key="task_board_empty_fixed_drops",
            name="无固定掉落任务",
            difficulty=MissionTemplate.Difficulty.JUNIOR,
            drop_table={},
            probability_drop_table={},
        )

        response = client.get(reverse("gameplay:tasks") + f"?mission={mission.key}")

        assert response.status_code == 200
        body = response.content.decode("utf-8")
        assert "掉落预览" in body
        assert "未配置" not in body

    def test_task_board_selects_matching_difficulty_tab_for_selected_mission(self, manor_with_user):
        _manor, client = manor_with_user
        mission = MissionTemplate.objects.create(
            key="task_board_selected_intermediate",
            name="指定中级任务",
            difficulty=MissionTemplate.Difficulty.INTERMEDIATE,
            daily_limit=3,
        )

        response = client.get(reverse("gameplay:tasks") + f"?mission={mission.key}")

        assert response.status_code == 200
        body = response.content.decode("utf-8")
        assert '<button class="tw-trade-tab active" data-tab="intermediate">中级任务</button>' in body
        assert '<div id="tab-intermediate" class="mission-tab-content active">' in body

    @pytest.mark.parametrize("tab,label", [("advanced", "高级任务"), ("series", "系列任务")])
    def test_task_board_preserves_requested_tab_without_selected_mission(self, manor_with_user, tab, label):
        _manor, client = manor_with_user

        response = client.get(reverse("gameplay:tasks") + f"?tab={tab}")

        assert response.status_code == 200
        body = response.content.decode("utf-8")
        assert f'<button class="tw-trade-tab active" data-tab="{tab}">{label}</button>' in body
        assert f'<div id="tab-{tab}" class="mission-tab-content active">' in body

    def test_task_board_separates_all_three_series_from_advanced_missions(self, manor_with_user):
        _manor, client = manor_with_user
        series_keys = (
            "sishui_huaxiong_chengwei",
            "hulao_qunying_zhan_lvbu",
            "baimenlou_mingyun_jueze",
            "biyou_candeng",
            "shier_xianyin",
            "fengbang_tianmen",
            "zhanlong_yanshan_shizi",
            "zhanlong_changban_tuwei",
            "zhanlong_changban_duanqiao",
            "zhanlong_wuhu_shizhen",
        )
        for key in (*series_keys, "task_board_regular_advanced"):
            MissionTemplate.objects.update_or_create(
                key=key,
                defaults={"name": key, "difficulty": "advanced", "daily_limit": 3, "available_weekdays": []},
            )

        response = client.get(reverse("gameplay:tasks") + "?tab=series")

        assert response.status_code == 200
        body = response.content.decode("utf-8")
        advanced = body.split('id="tab-advanced"', 1)[1].split('id="tab-series"', 1)[0]
        series = body.split('id="tab-series"', 1)[1].split('id="tab-guild"', 1)[0]
        assert body.index('data-tab="advanced"') < body.index('data-tab="series"') < body.index('data-tab="guild"')
        for key in series_keys:
            assert f'href="?mission={key}"' in series
            assert f'href="?mission={key}"' not in advanced
        assert 'href="?mission=task_board_regular_advanced"' in advanced
        assert 'href="?mission=task_board_regular_advanced"' not in series

    @pytest.mark.parametrize("key", ["baimenlou_mingyun_jueze", "biyou_candeng", "zhanlong_wuhu_shizhen"])
    def test_series_details_and_close_stay_on_series_tab(self, manor_with_user, key):
        _manor, client = manor_with_user
        MissionTemplate.objects.update_or_create(
            key=key,
            defaults={"name": key, "difficulty": "advanced", "daily_limit": 3, "available_weekdays": []},
        )

        response = client.get(reverse("gameplay:tasks") + f"?mission={key}&tab=advanced")

        assert response.status_code == 200
        assert response.context["active_tab"] == "series"
        expected_url = f'{reverse("gameplay:tasks")}?tab=series'
        body = response.content.decode("utf-8")
        assert '<div id="tab-series" class="mission-tab-content active">' in body
        assert f'href="{expected_url}" class="tw-btn-secondary tw-btn-sm" data-task-modal-close>关闭</a>' in body
        assert f'href="{expected_url}" class="tw-btn-secondary" data-task-modal-close>取消</a>' in body

    def test_task_board_detail_close_returns_to_selected_mission_tab(self, manor_with_user):
        _manor, client = manor_with_user
        mission = MissionTemplate.objects.create(
            key="task_board_close_advanced",
            name="关闭回高级任务",
            difficulty=MissionTemplate.Difficulty.ADVANCED,
            daily_limit=3,
        )

        response = client.get(reverse("gameplay:tasks") + f"?mission={mission.key}")

        assert response.status_code == 200
        body = response.content.decode("utf-8")
        expected_url = f'{reverse("gameplay:tasks")}?tab=advanced'
        assert (f'href="{expected_url}" class="tw-btn-secondary tw-btn-sm" ' "data-task-modal-close>关闭</a>") in body
        assert f'href="{expected_url}" class="tw-btn-secondary" data-task-modal-close>取消</a>' in body

    def test_task_board_mission_names_link_to_details_for_every_difficulty(self, manor_with_user):
        _manor, client = manor_with_user
        missions = [
            ("task_board_name_link_junior", "名称链接初级", "junior"),
            ("task_board_name_link_intermediate", "名称链接中级", "intermediate"),
            ("task_board_name_link_advanced", "名称链接高级", "advanced"),
        ]

        for key, name, difficulty in missions:
            MissionTemplate.objects.create(
                key=key,
                name=name,
                difficulty=difficulty,
                daily_limit=3,
            )

        response = client.get(reverse("gameplay:tasks"))

        assert response.status_code == 200
        body = response.content.decode("utf-8")
        for key, name, _difficulty in missions:
            pattern = rf'<a[^>]+href="\?mission={key}"[^>]*>{name}</a>'
            assert re.search(pattern, body)

    def test_task_board_only_lists_missions_available_for_current_weekday(self, manor_with_user, monkeypatch):
        _manor, client = manor_with_user
        MissionTemplate.objects.create(
            key="task_board_weekly_monday",
            name="周一出现任务",
            difficulty="junior",
            available_weekdays=[1],
        )
        MissionTemplate.objects.create(
            key="task_board_weekly_tuesday",
            name="周二出现任务",
            difficulty="junior",
            available_weekdays=[2],
        )
        MissionTemplate.objects.create(
            key="task_board_weekly_everyday",
            name="每日出现任务",
            difficulty="junior",
            available_weekdays=[],
        )
        monkeypatch.setattr(
            "gameplay.views.mission_helpers.timezone.localdate",
            lambda: date(2026, 5, 18),
        )

        response = client.get(reverse("gameplay:tasks"))

        assert response.status_code == 200
        body = response.content.decode("utf-8")
        assert "周一出现任务" in body
        assert "每日出现任务" in body
        assert "周二出现任务" not in body

    def test_task_board_mission_name_links_do_not_render_underlines(self, manor_with_user):
        _manor, client = manor_with_user
        mission = MissionTemplate.objects.create(
            key="task_board_name_link_no_underline",
            name="名称无下划线",
            difficulty="junior",
            daily_limit=3,
        )

        response = client.get(reverse("gameplay:tasks"))

        assert response.status_code == 200
        body = response.content.decode("utf-8")
        pattern = (
            rf'<a[^>]+class="[^"]*tw-mission-name-link[^"]*no-underline[^"]*hover:no-underline[^"]*"[^>]+'
            rf'href="\?mission={mission.key}"[^>]*>{mission.name}</a>'
        )
        assert re.search(pattern, body)

    def test_task_board_displays_entry_cost_and_disables_launch_when_missing(self, manor_with_user):
        manor, client = manor_with_user
        token = ItemTemplate.objects.create(
            key="task_board_entry_token",
            name="任务入场令",
            effect_type="resource",
            rarity="blue",
            tradeable=False,
            price=0,
            storage_space=1,
            is_usable=False,
        )
        mission = MissionTemplate.objects.create(
            key="task_board_entry_cost",
            name="入场消耗展示任务",
            difficulty="advanced",
            entry_cost={token.key: 2},
        )

        response = client.get(reverse("gameplay:tasks") + f"?mission={mission.key}")

        assert response.status_code == 200
        body = response.content.decode("utf-8")
        assert "入场消耗" in body
        assert "任务入场令 ×2" in body
        assert "持有 0" in body
        assert "信物不足" in body

        InventoryItem.objects.create(
            manor=manor,
            template=token,
            quantity=2,
            storage_location=InventoryItem.StorageLocation.WAREHOUSE,
        )
        response = client.get(reverse("gameplay:tasks") + f"?mission={mission.key}")

        body = response.content.decode("utf-8")
        assert "持有 2" in body
        assert "信物不足" not in body

    def test_task_board_uses_responsive_mission_table_column_classes(self, manor_with_user):
        _manor, client = manor_with_user
        MissionTemplate.objects.create(
            key="task_board_responsive_columns",
            name="移动端列宽任务",
            difficulty="junior",
            daily_limit=3,
        )

        response = client.get(reverse("gameplay:tasks"))

        assert response.status_code == 200
        body = response.content.decode("utf-8")
        assert 'class="tw-mission-name-col"' in body
        assert 'class="tw-mission-meta-col text-center"' in body
        assert 'class="tw-mission-action-col text-center"' in body

    def test_task_board_all_difficulty_tabs_share_junior_table_markup(self, manor_with_user):
        _manor, client = manor_with_user
        missions = [
            ("task_board_same_markup_junior", "初级统一任务", "junior"),
            ("task_board_same_markup_intermediate", "中级统一任务", "intermediate"),
            ("task_board_same_markup_advanced", "高级统一任务", "advanced"),
        ]

        for key, name, difficulty in missions:
            MissionTemplate.objects.create(
                key=key,
                name=name,
                difficulty=difficulty,
                daily_limit=3,
            )

        response = client.get(reverse("gameplay:tasks"))

        assert response.status_code == 200
        body = response.content.decode("utf-8")
        assert body.count('class="tw-mission-name-col">任务名称</th>') == 5
        assert body.count('class="tw-mission-meta-col text-center">类型</th>') == 5
        assert body.count('class="tw-mission-meta-col text-center">今日剩余</th>') == 4
        assert body.count('class="tw-mission-action-col text-center">操作</th>') == 4
        for key, name, _difficulty in missions:
            pattern = (
                rf'<td class="tw-mission-name-col">\s*'
                rf'<div class="task-mission-name">\s*'
                rf'<a class="tw-mission-name-link font-bold text-text-primary no-underline hover:no-underline" '
                rf'href="\?mission={key}">{name}</a>'
            )
            assert re.search(pattern, body)

    def test_task_board_selected_mission_hides_enemy_guest_names_below_cards(
        self,
        manor_with_user,
    ):
        _manor, client = manor_with_user
        GuestTemplate.objects.create(
            key="task_board_enemy_gray",
            name="灰阶敌将",
            archetype="military",
            rarity="gray",
        )
        GuestTemplate.objects.create(
            key="task_board_enemy_black",
            name="黑阶敌将",
            archetype="civil",
            rarity="black",
        )
        MissionTemplate.objects.create(
            key="task_board_enemy_rarity",
            name="测试敌方颜色",
            enemy_guests=[
                {"key": "task_board_enemy_gray", "label": "灰阶敌将"},
                {"key": "task_board_enemy_black", "label": "黑阶敌将"},
            ],
            daily_limit=3,
        )

        response = client.get(reverse("gameplay:tasks") + "?mission=task_board_enemy_rarity")

        assert response.status_code == 200
        body = response.content.decode("utf-8")
        assert body.count("tw-enemy-entry") >= 2
        assert "tw-enemy-meta" not in body
        assert '<span class="tw-guest-name-sm rarity-text-gray">灰阶敌将</span>' not in body
        assert '<span class="tw-guest-name-sm rarity-text-black">黑阶敌将</span>' not in body

    def test_task_board_enemy_avatar_shows_name_in_tooltip(self, manor_with_user, settings, tmp_path):
        _manor, client = manor_with_user
        settings.MEDIA_ROOT = tmp_path
        GuestTemplate.objects.create(
            key="task_board_boss_avatar_tooltip",
            name="关卡首领",
            archetype="military",
            rarity="orange",
            avatar=_png_upload("task-boss.png", "orange"),
        )
        mission = MissionTemplate.objects.create(
            key="task_board_boss_avatar_tooltip_mission",
            name="首领提示测试",
            enemy_guests=[{"key": "task_board_boss_avatar_tooltip", "label": "关卡首领"}],
        )

        response = client.get(reverse("gameplay:tasks") + f"?mission={mission.key}")

        assert response.status_code == 200
        body = response.content.decode("utf-8")
        assert '<button type="button" class="tw-item-cell tw-enemy-avatar-trigger" aria-label="关卡首领">' in body
        assert GuestTemplate.objects.get(key="task_board_boss_avatar_tooltip").avatar.name.endswith(".webp")
        assert '<img src="/media/guests/task-boss.webp" alt="" class="tw-enemy-avatar"' in body
        assert '<span class="tw-item-tooltip"><span class="tw-tooltip-header">关卡首领</span></span>' in body

    def test_task_board_selected_mission_omits_dynamic_travel_time_note(self, manor_with_user):
        _manor, client = manor_with_user
        mission = MissionTemplate.objects.create(
            key="task_board_without_travel_time_note",
            name="隐藏行军提示任务",
            difficulty="junior",
            daily_limit=3,
        )

        response = client.get(reverse("gameplay:tasks") + f"?mission={mission.key}")

        assert response.status_code == 200
        body = response.content.decode("utf-8")
        assert "双程时间按行军速度动态计算，最低 300 秒。" not in body

    def test_task_board_selected_defense_mission_omits_fixed_arrival_note(self, manor_with_user):
        _manor, client = manor_with_user
        mission = MissionTemplate.objects.create(
            key="task_board_without_fixed_arrival_note",
            name="隐藏来袭提示任务",
            difficulty="junior",
            daily_limit=3,
            is_defense=True,
        )

        response = client.get(reverse("gameplay:tasks") + f"?mission={mission.key}")

        assert response.status_code == 200
        body = response.content.decode("utf-8")
        assert "敌军来袭时间固定，等待战报回传。" not in body

    def test_task_board_selected_high_end_mission_hides_elite_enemy_name_row(
        self,
        manor_with_user,
        mission_templates,
    ):
        _manor, client = manor_with_user
        GuestTemplate.objects.update_or_create(
            key="task_barbarian_chanyu",
            defaults={
                "name": "蛮族单于",
                "archetype": "military",
                "rarity": "orange",
            },
        )

        response = client.get(reverse("gameplay:tasks") + "?mission=manzu_ruqin")

        assert response.status_code == 200
        body = response.content.decode("utf-8")
        assert "单于" in body
        assert "tw-enemy-entry" in body
        assert "tw-enemy-meta" not in body

    def test_task_board_selected_mission_groups_detail_sections_with_shared_frames(self, manor_with_user):
        _manor, client = manor_with_user
        mission = MissionTemplate.objects.create(
            key="task_board_detail_sections",
            name="分区样式任务",
            description="测试详情分区边框",
            difficulty="junior",
            daily_limit=3,
        )

        response = client.get(reverse("gameplay:tasks") + f"?mission={mission.key}")

        assert response.status_code == 200
        body = response.content.decode("utf-8")
        assert "任务简介" in body
        assert body.count("tw-task-detail-section") >= 3
