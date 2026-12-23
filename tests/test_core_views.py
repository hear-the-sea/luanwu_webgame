from __future__ import annotations

import re
from datetime import timedelta
from types import SimpleNamespace

import pytest
from django.contrib.messages import get_messages
from django.db import DatabaseError
from django.urls import reverse
from django.utils import timezone

from core.exceptions import GameError
from gameplay.constants import BUILDING_MAX_LEVELS
from gameplay.models import PlayerTechnology
from gameplay.services.manor.core import ensure_manor
from gameplay.services.resources import ResourceProductionBasis
from gameplay.views.read_helpers import PreparedManorRead


@pytest.mark.django_db
class TestCoreViews:
    """核心页面视图测试"""

    def test_home_page_anonymous(self, client):
        """匿名用户访问首页"""
        response = client.get(reverse("home"))
        assert response.status_code == 200

    def test_home_page_authenticated(self, authenticated_client):
        """登录用户访问首页"""
        ensure_manor(authenticated_client.user)
        response = authenticated_client.get(reverse("home"))
        assert response.status_code == 200
        assert "manor" in response.context

    def test_home_page_active_upgrades_show_cancel_forms_with_refund_warning(self, manor_with_user):
        manor, client = manor_with_user
        building = manor.buildings.first()
        building.is_upgrading = True
        building.upgrade_complete_at = timezone.now() + timedelta(minutes=5)
        building.save(update_fields=["is_upgrading", "upgrade_complete_at"])
        technology = PlayerTechnology.objects.create(
            manor=manor,
            tech_key="dao_attack",
            level=1,
            is_upgrading=True,
            upgrade_complete_at=timezone.now() + timedelta(minutes=10),
        )

        response = client.get(reverse("home"))

        body = response.content.decode("utf-8")
        assert response.status_code == 200
        assert f'action="{reverse("gameplay:cancel_building_upgrade", args=[building.pk])}"' in body
        assert f'action="{reverse("gameplay:cancel_technology_upgrade", args=[technology.tech_key])}"' in body
        assert body.count('class="js-production-cancel-form"') == 2
        for cancel_url in (
            reverse("gameplay:cancel_building_upgrade", args=[building.pk]),
            reverse("gameplay:cancel_technology_upgrade", args=[technology.tech_key]),
        ):
            form = re.search(r'<form[^>]*action="' + re.escape(cancel_url) + r'"[^>]*>(.*?)</form>', body, re.S)
            assert form is not None
            assert f'name="next" value="{reverse("home")}"' in form.group(1)
        assert "将退还 80% 已消耗资源（向下取整，受银库/粮仓上限封顶，超出部分将丢失；不退行动力、不产生声望）" in body
        assert "将退还 80% 已消耗银两（向下取整，受银库上限封顶，超出部分将丢失；不产生声望）" in body
        assert "/static/js/production-cancel.js" in body

    def test_home_page_syncs_resources_before_loading_context(self, authenticated_client, monkeypatch):
        ensure_manor(authenticated_client.user)
        calls = {"prepared": 0, "context": 0}
        manor = ensure_manor(authenticated_client.user)
        expected_production_basis = ResourceProductionBasis(
            hourly_rates=(("grain", 12.0),),
            personnel_grain_cost_per_hour=3,
        )

        def _fake_context(current_manor, *, production_basis=None):
            calls["context"] += 1
            assert current_manor is manor
            assert production_basis is expected_production_basis
            return {"manor": current_manor}

        monkeypatch.setattr(
            "gameplay.views.core.get_prepared_manor_for_read_result",
            lambda request, **_kwargs: calls.__setitem__("prepared", calls["prepared"] + 1)
            or PreparedManorRead(
                manor=manor,
                projection_result=expected_production_basis,
                projection_succeeded=True,
            ),
        )
        monkeypatch.setattr("gameplay.views.core.get_home_context", _fake_context)

        response = authenticated_client.get(reverse("home"))
        assert response.status_code == 200
        assert calls == {"prepared": 1, "context": 1}

    def test_home_page_raid_scout_countdowns_use_explicit_refresh_api(self, authenticated_client, monkeypatch):
        manor = ensure_manor(authenticated_client.user)
        now = timezone.now()

        monkeypatch.setattr(
            "gameplay.views.core.get_prepared_manor_for_read_result",
            lambda request, **_kwargs: PreparedManorRead(
                manor=manor,
                projection_result=None,
                projection_succeeded=True,
            ),
        )
        monkeypatch.setattr(
            "gameplay.views.core.get_home_context",
            lambda _manor: {
                "manor": manor,
                "resources": [],
                "resource_labels": {},
                "guests": [],
                "guest_count": 0,
                "active_runs": [],
                "upgrading_buildings": [],
                "upgrading_technologies": [],
                "total_guest_salary": 0,
                "building_income": [],
                "grain_production": 0,
                "personnel_grain_cost": 0,
                "player_troops": [],
                "active_scouts": [
                    SimpleNamespace(
                        id=11,
                        defender=SimpleNamespace(display_name="目标庄园"),
                        status="scouting",
                        next_state_at=now + timedelta(minutes=3),
                        get_status_display="侦察中",
                    )
                ],
                "active_raids": [
                    SimpleNamespace(
                        id=12,
                        defender=SimpleNamespace(display_name="目标庄园"),
                        status="marching",
                        next_state_at=now + timedelta(minutes=5),
                        get_status_display="行军中",
                        can_retreat=False,
                        is_retreating=False,
                    )
                ],
                "incoming_raids": [
                    SimpleNamespace(
                        id=13,
                        attacker=SimpleNamespace(display_name="来袭者", location_display="齐国 临淄"),
                        arrive_at=now + timedelta(minutes=7),
                    )
                ],
            },
        )

        response = authenticated_client.get(reverse("home"))

        assert response.status_code == 200
        body = response.content.decode("utf-8")
        refresh_url = reverse("gameplay:refresh_raid_activity_api")
        assert body.count(f'data-refresh-url="{refresh_url}"') == 3
        assert body.count('data-refresh-method="post"') == 3

    def test_home_page_all_refreshing_countdowns_expose_explicit_refresh_or_check_endpoint(
        self,
        authenticated_client,
        monkeypatch,
    ):
        manor = ensure_manor(authenticated_client.user)
        now = timezone.now()

        monkeypatch.setattr(
            "gameplay.views.core.get_prepared_manor_for_read_result",
            lambda request, **_kwargs: PreparedManorRead(
                manor=manor,
                projection_result=None,
                projection_succeeded=True,
            ),
        )
        monkeypatch.setattr(
            "gameplay.views.core.get_home_context",
            lambda _manor: {
                "manor": manor,
                "resources": [],
                "resource_labels": {},
                "guests": [],
                "guest_count": 0,
                "total_guest_salary": 0,
                "building_income": [],
                "grain_production": 0,
                "personnel_grain_cost": 0,
                "player_troops": [],
                "active_scouts": [
                    SimpleNamespace(
                        id=11,
                        defender=SimpleNamespace(display_name="目标庄园"),
                        status="scouting",
                        next_state_at=now + timedelta(minutes=3),
                        get_status_display="侦察中",
                    )
                ],
                "active_raids": [
                    SimpleNamespace(
                        id=12,
                        defender=SimpleNamespace(display_name="目标庄园"),
                        status="marching",
                        next_state_at=now + timedelta(minutes=5),
                        get_status_display="行军中",
                        can_retreat=False,
                        is_retreating=False,
                    )
                ],
                "incoming_raids": [
                    SimpleNamespace(
                        id=13,
                        attacker=SimpleNamespace(display_name="来袭者", location_display="齐国 临淄"),
                        arrive_at=now + timedelta(minutes=7),
                    )
                ],
                "active_guild_pvp_run": SimpleNamespace(
                    run=SimpleNamespace(id=21, defender_guild=SimpleNamespace(name="敌方帮会")),
                    display_hint="正在向敌方帮会进军",
                    display_eta_at=now + timedelta(minutes=6),
                    display_eta_label="到达",
                    can_retreat=True,
                    action_label="撤回",
                ),
                "incoming_guild_pvp_runs": [
                    SimpleNamespace(
                        run=SimpleNamespace(attacker_guild=SimpleNamespace(name="来袭帮会")),
                        display_hint="敌方帮会正在向本帮进军",
                        display_eta_at=now + timedelta(minutes=8),
                        display_eta_label="到达",
                    )
                ],
                "active_guild_mission": SimpleNamespace(
                    id=31,
                    template=SimpleNamespace(name="帮会巡防"),
                    return_at=now + timedelta(minutes=4),
                    can_retreat_from_home=False,
                ),
                "active_runs": [
                    SimpleNamespace(
                        id=41,
                        mission=SimpleNamespace(name="普通出征", is_defense=False),
                        is_retreating=False,
                        is_returning=False,
                        next_state_at=now + timedelta(minutes=9),
                        can_retreat=True,
                    )
                ],
                "active_resource_nodes": [
                    {
                        "id": 61,
                        "node_id": 601,
                        "node_tier": 3,
                        "node_name": "富银矿洞",
                        "has_hermit": False,
                        "status": "occupying",
                        "status_display": "占领中",
                        "is_reinforcement": False,
                        "guest_count": 2,
                        "troop_count": 200,
                        "in_flight_guest_count": 1,
                        "multiplier_percent": 115.0,
                        "node_remaining_percent": 80.5,
                        "incoming_count": 0,
                        "can_retreat": False,
                        "can_recall": True,
                        "requires_flee_confirm": False,
                        "early_recall_keep_percent": 80,
                        "next_state_at": (now + timedelta(hours=2)).isoformat(),
                        "next_state_at_display": "",
                        "event_title": "资源点占领：3级 富银矿洞",
                        "deadline_label": "预计采空",
                        "detail_url": f"{reverse('gameplay:map')}?region=resource_nodes",
                        "retreat_url": reverse("gameplay:retreat_resource_node_api", kwargs={"occupation_id": 61}),
                        "recall_url": reverse("gameplay:recall_resource_node_api", kwargs={"occupation_id": 61}),
                    }
                ],
                "upgrading_buildings": [
                    SimpleNamespace(
                        id=51,
                        level=1,
                        upgrade_complete_at=now + timedelta(minutes=2),
                        building_type=SimpleNamespace(name="农田"),
                    )
                ],
                "upgrading_technologies": [
                    SimpleNamespace(
                        level=2,
                        upgrade_complete_at=now + timedelta(minutes=10),
                        display_name="刀兵攻击",
                        tech_key="dao_attack",
                    )
                ],
            },
        )

        response = authenticated_client.get(reverse("home"))

        assert response.status_code == 200
        body = response.content.decode("utf-8")
        countdown_tags = re.findall(r"<span class=\"countdown\".*?>", body, flags=re.DOTALL)
        refreshing_countdowns = [tag for tag in countdown_tags if 'data-refresh="1"' in tag]
        assert refreshing_countdowns
        for tag in refreshing_countdowns:
            assert 'data-refresh-url="' in tag or 'data-check-url="' in tag
        assert reverse("gameplay:refresh_raid_activity_api") in body
        assert reverse("gameplay:refresh_resource_node_activity_api") in body
        assert reverse("gameplay:refresh_mission_runs_api") in body
        assert reverse("gameplay:refresh_building_upgrades_api") in body
        assert reverse("gameplay:refresh_technology_upgrades_api") in body
        assert reverse("guilds:refresh_pvp_activity_api") in body
        assert reverse("guilds:refresh_mission_runs_api") in body

    def test_home_page_uses_external_landing_script_for_retreat_and_collapse_actions(
        self,
        authenticated_client,
        monkeypatch,
    ):
        manor = ensure_manor(authenticated_client.user)
        now = timezone.now()

        monkeypatch.setattr(
            "gameplay.views.core.get_prepared_manor_for_read_result",
            lambda request, **_kwargs: PreparedManorRead(
                manor=manor,
                projection_result=None,
                projection_succeeded=True,
            ),
        )
        monkeypatch.setattr(
            "gameplay.views.core.get_home_context",
            lambda _manor: {
                "manor": manor,
                "resources": [],
                "resource_labels": {},
                "guests": [],
                "guest_count": 0,
                "active_runs": [],
                "upgrading_buildings": [],
                "upgrading_technologies": [],
                "total_guest_salary": 0,
                "building_income": [],
                "grain_production": 0,
                "personnel_grain_cost": 0,
                "player_troops": [],
                "incoming_raids": [],
                "active_scouts": [
                    SimpleNamespace(
                        id=11,
                        defender=SimpleNamespace(display_name="目标庄园"),
                        status="scouting",
                        next_state_at=now + timedelta(minutes=3),
                        get_status_display="侦察中",
                    )
                ],
                "active_raids": [
                    SimpleNamespace(
                        id=12,
                        defender=SimpleNamespace(display_name="目标庄园"),
                        status="marching",
                        next_state_at=now + timedelta(minutes=5),
                        get_status_display="行军中",
                        can_retreat=True,
                        is_retreating=False,
                    )
                ],
            },
        )

        response = authenticated_client.get(reverse("home"))

        assert response.status_code == 200
        body = response.content.decode("utf-8")
        assert "css/landing-page.css" in body
        assert "js/landing-page.js" in body
        assert 'data-retreat-url="/manor/api/map/raid/12/retreat/"' in body
        assert "<style>" not in body
        assert "manor-collapse-states" not in body
        assert "document.querySelectorAll('.scout-retreat-form')" not in body
        assert "fetch('/manor/api/map/raid/'" not in body

    def test_dashboard_requires_login(self, client):
        """仪表盘需要登录"""
        response = client.get(reverse("gameplay:dashboard"))
        assert response.status_code == 302

    def test_dashboard_authenticated(self, manor_with_user):
        """登录用户访问仪表盘"""
        _manor, client = manor_with_user
        response = client.get(reverse("gameplay:dashboard"))
        assert response.status_code == 200
        assert "buildings" in response.context

    def test_dashboard_displays_architecture_discounted_upgrade_cost(self, manor_with_user):
        manor, client = manor_with_user
        PlayerTechnology.objects.update_or_create(
            manor=manor,
            tech_key="architecture",
            defaults={"level": 2},
        )

        response = client.get(reverse("gameplay:dashboard"))

        assert response.status_code == 200
        body = response.content.decode("utf-8")
        assert "建筑科技减免 10%" in body
        assert "原价：" in body

    def test_dashboard_uses_selector_context(self, manor_with_user, monkeypatch):
        manor, client = manor_with_user
        calls = {"selector": 0}

        monkeypatch.setattr("gameplay.views.core.get_prepared_manor_for_read", lambda request, **kwargs: manor)
        from gameplay.selectors.core import get_dashboard_context as real_get_dashboard_context

        def _fake_selector(current_manor, *, category):
            calls["selector"] += 1
            assert current_manor is manor
            return real_get_dashboard_context(current_manor, category=category)

        monkeypatch.setattr("gameplay.views.core.get_dashboard_context", _fake_selector)

        response = client.get(reverse("gameplay:dashboard"))

        assert response.status_code == 200
        assert calls["selector"] == 1
        assert "buildings" in response.context

    def test_dashboard_refresh_database_error_does_not_500(self, manor_with_user, monkeypatch):
        """数据库故障时仪表盘应静默降级而不是返回500。"""
        _manor, client = manor_with_user
        monkeypatch.setattr(
            "gameplay.views.core.project_resource_production_for_read",
            lambda *_args, **_kwargs: (_ for _ in ()).throw(DatabaseError("db down")),
        )

        response = client.get(reverse("gameplay:dashboard"))
        assert response.status_code == 200
        messages = [str(message) for message in get_messages(response.wsgi_request)]
        assert messages == []

    def test_dashboard_refresh_programming_error_bubbles_up(self, manor_with_user, monkeypatch):
        """编程错误不应被页面层吞掉。"""
        _manor, client = manor_with_user
        monkeypatch.setattr(
            "gameplay.views.core.project_resource_production_for_read",
            lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError("boom")),
        )

        with pytest.raises(RuntimeError, match="boom"):
            client.get(reverse("gameplay:dashboard"))

    def test_authenticated_layout_contains_partial_nav_markers(self, manor_with_user):
        """认证页面应包含局部导航刷新容器与脚本。"""
        _manor, client = manor_with_user
        response = client.get(reverse("gameplay:dashboard"))
        assert response.status_code == 200
        body = response.content.decode("utf-8")
        assert 'id="main-nav"' in body
        assert 'id="info-bar"' in body
        assert 'id="page-shell"' in body
        assert 'id="page-extra-scripts"' in body
        assert "js/nav_partial.js" in body
        assert body.count('data-partial-nav="1"') >= 12
        assert f'href="{reverse("gameplay:warehouse")}" data-partial-nav="1"' in body
        assert f'href="{reverse("trade:trade")}" data-partial-nav="1"' in body

    def test_authenticated_pages_use_unified_browser_title(self, manor_with_user):
        """认证页面应统一渲染游戏主标题。"""
        _manor, client = manor_with_user

        dashboard_response = client.get(reverse("gameplay:dashboard"))
        assert dashboard_response.status_code == 200
        assert "<title>春秋乱世庄园主</title>" in dashboard_response.content.decode("utf-8")

        home_response = client.get(reverse("home"))
        assert home_response.status_code == 200
        assert "<title>春秋乱世庄园主</title>" in home_response.content.decode("utf-8")

    def test_guest_layout_uses_shared_class_instead_of_inline_style(self, client):
        response = client.get(reverse("accounts:login"))

        assert response.status_code == 200
        body = response.content.decode("utf-8")
        assert 'class="content-area content-area--guest"' in body
        assert (
            'style="padding: 20px; min-height: 400px; display: flex; align-items: center; justify-content: center;"'
            not in body
        )

    def test_authenticated_home_menu_uses_shared_classes_instead_of_inline_styles(self, manor_with_user):
        _manor, client = manor_with_user

        response = client.get(reverse("home"))

        assert response.status_code == 200
        body = response.content.decode("utf-8")
        assert 'class="nav-tab nav-tab--messages ' in body
        assert 'style="position: relative;"' not in body
        assert 'style="display: contents;"' not in body
        assert 'style="width: 100%; border: 1px solid #5A2D0C; cursor: pointer;"' not in body

    def test_home_sidebar_uses_real_links_and_no_placeholder_values(self, manor_with_user):
        """首页侧栏只展示真实入口，不再保留伪链接或硬编码业务值。"""
        manor, client = manor_with_user
        manor.action_points = 987
        manor.action_points_updated_at = timezone.now()
        manor.save(update_fields=["action_points", "action_points_updated_at"])

        response = client.get(reverse("home"))

        assert response.status_code == 200
        body = response.content.decode("utf-8")
        assert 'href="#"' not in body
        assert "1000/1000" not in body
        assert "987/1000" in body
        assert "贡献积分" not in body
        assert "当前贡献" in body
        assert "未加入帮会" in body
        assert f'href="{reverse("accounts:profile")}"' not in body
        assert f'href="{reverse("gameplay:daily_checklist")}"' in body
        assert "每日必做" in body
        assert f'href="{reverse("gameplay:ranking")}" class="btn-menu"' in body
        assert f'href="{reverse("gameplay:guide")}" class="btn-menu"' in body
        assert f'href="{reverse("gameplay:messages")}" class="btn-menu"' in body
        assert f'href="{reverse("gameplay:settings")}" class="btn-menu"' in body

    def test_guide_page_renders_beginner_tips_with_shared_layout(self, manor_with_user):
        _manor, client = manor_with_user

        response = client.get(reverse("gameplay:guide"))

        assert response.status_code == 200
        body = response.content.decode("utf-8")
        assert "游戏攻略" in body
        assert "粮食主要靠农田" in body
        assert "放大镜" in body
        assert "打工宝箱" in body
        assert "远程回合 → 先攻回合 → 普通回合" in body
        assert "弓系专属" in body
        assert "先护院、后门客" in body
        assert "护院先盯克制并掩护门客" in body
        assert "1000 名" in body
        assert "非装备基础属性" in body
        assert "护院没粮会跑路，钱庄没钱也会遣散" in body
        assert "同款兵种加成类器械最多仅前 5 件生效" in body
        assert "天梯赛" in body
        assert "1000 银两" in body
        assert "20%" in body
        assert "自定义门客卡" in body
        for anchor in ("guests", "troops", "work", "expeditions", "economy"):
            assert f'href="#{anchor}"' in body
            assert f'id="{anchor}"' in body
        assert "跳到攻略正文" in body
        assert "css/guide.css" in body
        assert "js/guide-page.js" in body
        assert 'class="dashboard"' in body
        assert body.count('class="guide-section"') == 5
        assert body.count('class="guide-tips"') == 5
        assert "洗髓效果与洗髓丹次数清空" in body
        assert "50 级及以上不能再吃经验果" in body
        assert "每 3 小时掉 1 点忠诚度" in body
        assert "绑定装备不能用于募兵" in body
        assert "基础阵亡概率高达" in body
        assert "中途召回既没奖励也不退行动力" in body
        assert "阵容快照" in body
        assert "个人任务、踢馆、侦察与野外资源点共享 5 个行动位上限" in body
        assert "1.5 倍行军时间" in body
        assert "踢馆掠夺规则" in body
        assert "银两会留保底" in body
        assert "不会一次搬空" in body
        assert "连输有免抢保护" in body
        assert "野外资源点占领玩法" in body
        assert f'href="{reverse("gameplay:map")}?region=resource_nodes"' in body
        assert "占领中可续派增援合流提速" in body
        assert "全员零损失安全折返" in body
        assert "无主之地" in body
        assert "250%" in body
        assert "隐士现踪" in body
        assert "40 万银两 + 10 玄铁精华" in body
        assert "帮会周本三关齐攻" in body
        assert "声望达到 2000 且账号注册满 3 天" in body
        assert "消费声望" not in body
        assert "3～15 分钟" in body
        assert "真人" not in body
        assert "虚拟玩家" not in body
        assert "10% 交易税" in body
        assert "冻结对应金条" in body
        assert "最低中标价（末位中标出价）统一结算" in body
        assert "只能加价、不能主动撤单或降价" in body
        assert "合成装备时" in body
        assert "guide-summary" not in body
        assert "guide-tile" not in body

    def test_home_page_displays_resource_node_expedition_reinforcement_and_occupation(self, client, django_user_model):
        from gameplay.models import MapResourceNode
        from gameplay.services.resource_nodes import deploy_to_resource_node, process_resource_node_arrival
        from guests.models import Guest, GuestStatus, GuestTemplate

        user = django_user_model.objects.create_user(username="home_rn_owner", password="pass12345")
        enemy_user = django_user_model.objects.create_user(username="home_rn_enemy", password="pass12345")
        manor = ensure_manor(user)
        enemy_manor = ensure_manor(enemy_user)
        for m in (manor, enemy_manor):
            m.newbie_protection_until = None
            m.action_points = 500
            m.save(update_fields=["newbie_protection_until", "action_points"])

        def _mk_guest(target_manor, key: str, name: str) -> Guest:
            tpl, _ = GuestTemplate.objects.get_or_create(
                key=key,
                defaults={
                    "name": name,
                    "archetype": "military",
                    "rarity": "blue",
                    "base_attack": 150,
                    "base_intellect": 100,
                    "base_defense": 120,
                    "base_agility": 100,
                    "base_luck": 60,
                    "base_hp": 2500,
                },
            )
            return Guest.objects.create(
                manor=target_manor,
                template=tpl,
                level=95,
                force=9000,
                intellect=4000,
                defense_stat=5000,
                agility=4000,
                current_hp=120_000,
                status=GuestStatus.IDLE,
            )

        g1 = _mk_guest(manor, "home_rn_g1", "首页出征将")
        g2 = _mk_guest(manor, "home_rn_g2", "首页增援将")
        g_enemy = _mk_guest(enemy_manor, "home_rn_enemy_g", "来袭敌将")

        now = timezone.now()
        node = MapResourceNode.objects.create(
            template_key="t1_shallow_silver",
            name="青石银矿",
            tier=1,
            node_kind="silver",
            region="east",
            coordinate_x=150,
            coordinate_y=150,
            status=MapResourceNode.Status.OPEN,
            npc_cleared=True,
            base_hourly_yield={"resources": {"silver": 12_000}, "items": {}},
            initial_pool={"resources": {"silver": 108_000}, "items": {}},
            remaining_pool={"resources": {"silver": 108_000}, "items": {}},
            pool_units_total=900_000,
            pool_units_remaining=900_000,
            expires_at=now + timedelta(hours=20),
        )

        client.force_login(user)

        # 1) 出征行军中：首页显示“资源点出征”、撤退按钮与行动位 1 / 5
        main_occ = deploy_to_resource_node(manor, node.pk, [g1.pk], {}, now=now)
        resp_march = client.get(reverse("home"))
        assert resp_march.status_code == 200
        html_march = resp_march.content.decode("utf-8")
        assert "行动位 1 / 5" in html_march
        assert "资源点出征：1级 青石银矿" in html_march
        assert "出征行军中" in html_march
        assert 'data-rn-home-action="retreat"' in html_march
        assert reverse("gameplay:refresh_resource_node_activity_api") in html_march
        assert main_occ.node.name in html_march
        rn_row_march = html_march.split('data-resource-node-home-event="', 1)[1].split("</tr>", 1)[0]
        assert ">查看</a>" not in rn_row_march

        # 2) 抵达占领 + 派兵增援：首页同时显示“资源点占领”和“资源点增援”，行动位变为 2 / 5
        arrive_t = main_occ.arrive_at
        assert process_resource_node_arrival(main_occ.pk, now=arrive_t) is True
        reinf_occ = deploy_to_resource_node(manor, node.pk, [g2.pk], {}, now=arrive_t + timedelta(minutes=1))
        assert reinf_occ.is_reinforcement is True
        resp_both = client.get(reverse("home"))
        assert resp_both.status_code == 200
        html_both = resp_both.content.decode("utf-8")
        assert "行动位 2 / 5" in html_both
        assert "资源点占领：1级 青石银矿" in html_both
        assert "占领采集中" in html_both
        assert "在途增援 +1名门客" in html_both
        assert "资源点增援：1级 青石银矿" in html_both
        assert "增援行军中" in html_both
        assert 'data-rn-home-action="recall"' in html_both

        # 3) 增援抵达合流后：增援行消失，合并回 1 个行动位（1 / 5）；敌军来袭时拆分为独立「敌袭」事件，占领行保留「召回」而非「弃点撤军」
        assert process_resource_node_arrival(reinf_occ.pk, now=reinf_occ.arrive_at) is True
        enemy_occ = deploy_to_resource_node(
            enemy_manor, node.pk, [g_enemy.pk], {}, now=reinf_occ.arrive_at + timedelta(seconds=10)
        )
        resp_merged = client.get(reverse("home"))
        assert resp_merged.status_code == 200
        html_merged = resp_merged.content.decode("utf-8")
        refresh_rn_url = reverse("gameplay:refresh_resource_node_activity_api")
        assert "行动位 1 / 5" in html_merged
        assert "资源点占领：1级 青石银矿" in html_merged
        assert "资源点增援：1级 青石银矿" not in html_merged
        assert enemy_occ.arrive_at is not None
        assert "data-resource-node-incoming-event=" in html_merged
        rn_incoming_row = html_merged.split('data-resource-node-incoming-event="', 1)[1].split("</tr>", 1)[0]
        assert "敌袭" in rn_incoming_row
        assert "1级 青石银矿" in rn_incoming_row
        assert "1支敌军正在来袭" in rn_incoming_row
        assert f'data-countdown="{enemy_occ.arrive_at.isoformat()}"' in rn_incoming_row
        assert f'data-refresh-url="{refresh_rn_url}"' in rn_incoming_row
        assert ">查看</a>" in rn_incoming_row
        assert 'data-confirm-flee="1"' in html_merged
        assert "弃点撤军" not in html_merged
        rn_row_merged = html_merged.split('data-resource-node-home-event="', 1)[1].split("</tr>", 1)[0]
        assert "警报：" not in rn_row_merged
        assert ">召回</button>" in rn_row_merged
        assert ">查看</a>" not in rn_row_merged

        # 世界地图页不再展示顶部「当前战况」，且未满 5/5 时隐藏上限横幅
        resp_map = client.get(reverse("gameplay:map"))
        assert resp_map.status_code == 200
        html_map = resp_map.content.decode("utf-8")
        assert "当前战况" not in html_map
        assert "data-active-battle-section" not in html_map
        assert "data-expedition-limit-alert hidden" in html_map
        assert "data-expedition-limit-alert-title" in html_map

    def test_authenticated_layout_loads_chat_widget_modules_in_order(self, manor_with_user):
        """聊天挂件脚本应按 core -> renderer -> layout -> connection -> main 的顺序加载。"""
        _manor, client = manor_with_user

        response = client.get(reverse("gameplay:dashboard"))

        assert response.status_code == 200
        body = response.content.decode("utf-8")
        core_script = "js/chat_widget_core.js"
        renderer_script = "js/chat_widget_renderer.js"
        layout_script = "js/chat_widget_layout.js"
        connection_script = "js/chat_widget_connection.js"
        main_script = "js/chat_widget.js"
        assert core_script in body
        assert renderer_script in body
        assert layout_script in body
        assert connection_script in body
        assert main_script in body
        assert body.index(core_script) < body.index(renderer_script) < body.index(layout_script)
        assert body.index(layout_script) < body.index(connection_script) < body.index(main_script)

    def test_dashboard_upgrading_building_has_auto_refresh_countdown(self, manor_with_user):
        """建筑升级倒计时应携带自动刷新标记。"""
        manor, client = manor_with_user
        building = manor.buildings.select_related("building_type").first()
        assert building is not None
        building.is_upgrading = True
        building.upgrade_complete_at = timezone.now() + timezone.timedelta(minutes=5)
        building.save(update_fields=["is_upgrading", "upgrade_complete_at"])

        response = client.get(
            reverse(
                "gameplay:buildings_category",
                kwargs={"category": building.building_type.category},
            )
        )
        assert response.status_code == 200
        body = response.content.decode("utf-8")
        assert 'data-countdown="' in body
        assert 'data-refresh="1"' in body
        assert reverse("gameplay:refresh_building_upgrades_api") in body
        assert 'data-refresh-method="post"' in body
        assert 'data-format="hours-minutes"' in body
        assert "5分钟" in body

    def test_dashboard_max_level_building_shows_maxed_state(self, manor_with_user):
        """达到建筑等级上限时，页面应显示满级、禁用升级按钮，并将升级消耗显示为 /。"""
        manor, client = manor_with_user
        building = manor.buildings.select_related("building_type").get(building_type__key="juxianzhuang")
        max_level = BUILDING_MAX_LEVELS[building.building_type.key]
        building.level = max_level
        building.is_upgrading = False
        building.upgrade_complete_at = None
        building.save(update_fields=["level", "is_upgrading", "upgrade_complete_at"])

        response = client.get(
            reverse(
                "gameplay:buildings_category",
                kwargs={"category": building.building_type.category},
            )
        )
        assert response.status_code == 200
        body = response.content.decode("utf-8")
        assert f"等级 {max_level} / {max_level} 满级" in body
        assert "<span>/</span>" in body
        assert "disabled>已满级</button>" in body

    def test_settings_page(self, manor_with_user):
        """设置页面"""
        _manor, client = manor_with_user
        response = client.get(reverse("gameplay:settings"))
        assert response.status_code == 200

    def test_settings_page_uses_selector_context(self, manor_with_user, monkeypatch):
        manor, client = manor_with_user
        calls = {"selector": 0}

        monkeypatch.setattr(
            "gameplay.views.core.get_settings_page_context",
            lambda current_manor: calls.__setitem__("selector", calls["selector"] + 1) or {"rename_card_count": 9},
        )

        response = client.get(reverse("gameplay:settings"))

        assert response.status_code == 200
        assert calls["selector"] == 1
        assert response.context["rename_card_count"] == 9

    def test_rename_manor_known_error_shows_message(self, manor_with_user, monkeypatch):
        _manor, client = manor_with_user
        monkeypatch.setattr(
            "gameplay.views.core.rename_manor",
            lambda *_args, **_kwargs: (_ for _ in ()).throw(GameError("rename blocked")),
        )

        response = client.post(reverse("gameplay:rename_manor"), {"new_name": "新庄园名"})
        assert response.status_code == 302
        assert response.url == reverse("gameplay:settings")
        messages = [str(m) for m in get_messages(response.wsgi_request)]
        assert any("rename blocked" in m for m in messages)

    def test_rename_manor_legacy_value_error_bubbles_up(self, manor_with_user, monkeypatch):
        _manor, client = manor_with_user
        monkeypatch.setattr(
            "gameplay.views.core.rename_manor",
            lambda *_args, **_kwargs: (_ for _ in ()).throw(ValueError("legacy rename blocked")),
        )

        with pytest.raises(ValueError, match="legacy rename blocked"):
            client.post(reverse("gameplay:rename_manor"), {"new_name": "新庄园名"})

    def test_rename_manor_database_error_does_not_500(self, manor_with_user, monkeypatch):
        _manor, client = manor_with_user
        monkeypatch.setattr(
            "gameplay.views.core.rename_manor",
            lambda *_args, **_kwargs: (_ for _ in ()).throw(DatabaseError("db down")),
        )

        response = client.post(reverse("gameplay:rename_manor"), {"new_name": "新庄园名"})
        assert response.status_code == 302
        assert response.url == reverse("gameplay:settings")
        messages = [str(m) for m in get_messages(response.wsgi_request)]
        assert any("操作失败，请稍后再试" in m for m in messages)

    def test_rename_manor_programming_error_bubbles_up(self, manor_with_user, monkeypatch):
        _manor, client = manor_with_user
        monkeypatch.setattr(
            "gameplay.views.core.rename_manor",
            lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError("boom")),
        )

        with pytest.raises(RuntimeError, match="boom"):
            client.post(reverse("gameplay:rename_manor"), {"new_name": "新庄园名"})

    def test_ranking_page(self, manor_with_user):
        """声望页面"""
        _manor, client = manor_with_user
        response = client.get(reverse("gameplay:ranking"))
        assert response.status_code == 200
        assert "ranking" in response.context
        body = response.content.decode("utf-8")
        assert "当前声望：" in body
        assert "暂无庄园上榜，快来拔得头筹吧！" in body
        assert "刷新" not in body
        assert "声望进度" not in body
        assert "排行榜" not in body

    def test_ranking_page_uses_selector_context(self, manor_with_user, monkeypatch):
        manor, client = manor_with_user
        calls = {"selector": 0}
        from gameplay.selectors.core import get_ranking_page_context as real_get_ranking_page_context

        def _fake_selector(current_manor):
            calls["selector"] += 1
            assert current_manor.pk == manor.pk
            return real_get_ranking_page_context(current_manor)

        monkeypatch.setattr("gameplay.views.core.get_ranking_page_context", _fake_selector)

        response = client.get(reverse("gameplay:ranking"))

        assert response.status_code == 200
        assert calls["selector"] == 1
        assert "ranking" in response.context
