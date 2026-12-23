"""无数据库渲染演武秘境与踢馆出征页，供 Playwright 验证移动端与多列门客网格。"""

import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace as Obj

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
import pytest  # noqa: E402, F401

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
import django  # noqa: E402

django.setup()

from bs4 import BeautifulSoup  # noqa: E402
from django.template.loader import render_to_string  # noqa: E402
from django.test import RequestFactory  # noqa: E402

view = sys.argv[1]
now = datetime(2026, 11, 24, 22, 0, tzinfo=timezone.utc)
mock_user = Obj(
    is_authenticated=True,
    is_staff=False,
    id=1,
    username="layout_tester",
    title="校尉",
    manor=Obj(
        display_name="锦绣山庄",
        region_display="关中",
        coordinate_x=12,
        coordinate_y=34,
        silver=120000,
        silver_capacity=500000,
        grain_capacity=50000,
        retainer_count=10,
        retainer_capacity=20,
        arena_coins=5000,
    ),
)


def build_arena_tabs(active_key):
    return [
        {"key": "registration", "label": "赛事报名", "url": "/gameplay/arena/", "active": active_key == "registration"},
        {"key": "ring", "label": "演武台", "url": "/gameplay/arena/rings/", "active": active_key == "ring"},
        {"key": "trial", "label": "演武秘境", "url": "/gameplay/arena/trial/", "active": active_key == "trial"},
        {"key": "events", "label": "赛事查看", "url": "/gameplay/arena/events/", "active": active_key == "events"},
        {
            "key": "exchange",
            "label": "奖励兑换",
            "url": "/gameplay/arena/exchange/",
            "active": active_key == "exchange",
        },
    ]


guests = [
    Obj(
        id=idx + 1,
        display_name=name,
        avatar_url="",
        archetype="civil" if name == "诸葛孔明" else "military",
        template=Obj(rarity=rarity),
        level=120 - idx * 2,
        current_hp=16000 - idx * 400,
        max_hp=16000 - idx * 400,
        troop_capacity=1200 - idx * 40,
        agility=2000 - idx * 30,
    )
    for idx, (name, rarity) in enumerate(
        [
            ("吕奉先", "orange"),
            ("常山赵子龙", "orange"),
            ("诸葛孔明", "orange"),
            ("东方不败", "purple"),
            ("独孤求败", "purple"),
            ("西门吹雪", "purple"),
            ("令狐冲", "blue"),
            ("张无忌", "blue"),
        ]
    )
]

if view == "trial":
    request = RequestFactory().get("/gameplay/arena/trial/?floor=16")
    request.user = mock_user
    request.resolver_match = Obj(url_name="arena_trial", view_name="gameplay:arena_trial")
    floor_rows = [
        {
            "floor": floor,
            "title": f"秘境试炼·第{floor}重关隘",
            "feature_tag": "铁壁反击" if floor == 16 else "常规试炼",
            "mechanic_summary": "双阵接力，守军附带护盾且有助阵护院。" if floor == 16 else "",
            "counter_tip": "优先安排主力破前锋，副队策攻收尾。" if floor == 16 else "",
            "max_guests_per_team": 4 if floor == 16 else 5,
            "max_rounds": 15 if floor == 16 else None,
            "is_boss_floor": floor % 5 == 0,
            "required_teams": 1 if floor <= 15 else 2,
            "cleared": floor <= 15,
            "unlocked": floor <= 16,
            "is_selected": floor == 16,
            "best_rounds": 6 if floor <= 15 else None,
            "latest_attempt": (
                {
                    "passed": False,
                    "total_rounds": 16,
                    "report_ids": [1001, 1002],
                    "reward_summary": {"timeout": True, "max_rounds": 15},
                }
                if floor == 16
                else None
            ),
            "reward_parts": ["角斗币×80", "银两×50,000"],
        }
        for floor in range(1, 31)
    ]
    target_row = floor_rows[15]
    html = render_to_string(
        "gameplay/arena/trial.html",
        {
            "request": request,
            "user": mock_user,
            "csrf_token": "fixture-csrf",
            "arena_tabs": build_arena_tabs("trial"),
            "show_arena_hero_card": False,
            "trial_cycle": Obj(
                theme_name="玄铁演武",
                affix_summary="我方文门客智力+15%、运势+18%，武门客生命+12%、防御+12%。",
                ends_at=now,
            ),
            "trial_theme_cfg": {"summary": "我方文门客智力+15%、运势+18%，武门客生命+12%、防御+12%。"},
            "trial_progress": Obj(total_clear_rounds=48),
            "highest_cleared": 15,
            "total_floors": 35,
            "target_floor": 16,
            "target_floor_cfg": {"title": "双阵接力·白门铁壁", "is_boss_floor": True},
            "target_floor_row": target_row,
            "target_latest_attempt": target_row["latest_attempt"],
            "target_waves": [
                {
                    "team_no": 1,
                    "name": "前锋铁骑阵",
                    "level": 92,
                    "enemies": [{"name": "白门楼张辽", "avatar": ""}, {"name": "陷阵营高顺", "avatar": ""}],
                    "defender_troops": [{"key": "heavy_cav", "name": "重甲骑兵", "count": 400}],
                    "trait_tags": ["重甲防御"],
                    "preferred_archetype": "any",
                    "difficulty_score": 100.0,
                },
                {
                    "team_no": 2,
                    "name": "后军重盾阵",
                    "level": 95,
                    "enemies": [{"name": "燕山铁背熊", "avatar": ""}, {"name": "秘境药师", "avatar": ""}],
                    "defender_troops": [],
                    "trait_tags": ["超高物防"],
                    "preferred_archetype": "civil",
                    "difficulty_score": 90.0,
                },
            ],
            "required_teams": 2,
            "team_slots": [1, 2],
            "team_slot_rows": [
                {"team_no": 1, "wave_name": "前锋铁骑阵", "preferred_archetype": "any", "priority_order": 1},
                {"team_no": 2, "wave_name": "后军重盾阵", "preferred_archetype": "civil", "priority_order": 2},
            ],
            "max_guests_per_team": 4,
            "default_max_guests_per_team": 5,
            "trial_action_point_cost": 10,
            "current_action_points": 1000,
            "ranking_min_floor": 30,
            "ranking_rounds_min_floor": 26,
            "max_reward_rank": 50,
            "my_ranking_summary": {
                "highest_cleared_floor": 15,
                "total_clear_rounds": 0,
                "qualified": False,
                "rank": None,
                "in_reward_zone": False,
            },
            "sweep_plan": {
                "can_sweep": True,
                "prev_highest": 30,
                "from_floor": 16,
                "to_floor": 25,
                "floors_count": 10,
                "ap_cost": 50,
                "ap_per_floor": 5,
            },
            "floor_rows": floor_rows,
            "available_guests": guests,
            "leaderboard_rows": [
                {
                    "rank": 1,
                    "manor_name": "云梦大泽庄园",
                    "username": "yunmeng_player",
                    "highest_cleared_floor": 35,
                    "total_clear_rounds": 88,
                    "is_me": False,
                },
                {
                    "rank": 2,
                    "manor_name": "锦绣山庄",
                    "username": "layout_tester",
                    "highest_cleared_floor": 15,
                    "total_clear_rounds": 48,
                    "is_me": True,
                },
            ],
            "ranking_tiers": [
                {"label": "第 1 名", "min_floor": 1, "rewards": ["角斗币×1200", "银两×500,000", "洗髓丹×3"]},
                {"label": "第 2-3 名", "min_floor": 1, "rewards": ["角斗币×800", "银两×350,000", "洗髓丹×2"]},
            ],
        },
    )
elif view == "arena_registration":
    request = RequestFactory().get("/gameplay/arena/")
    request.user = mock_user
    request.resolver_match = Obj(url_name="arena", view_name="gameplay:arena")
    html = render_to_string(
        "gameplay/arena/registration.html",
        {
            "request": request,
            "user": mock_user,
            "manor": mock_user.manor,
            "csrf_token": "fixture-csrf",
            "arena_tabs": build_arena_tabs("registration"),
            "show_arena_hero_card": True,
            "arena_registration_layout": True,
            "arena_event": {
                "name": "天下布武",
                "description": "武林盛会",
                "player_limit": 8,
                "round_interval_label": "10分钟",
                "rules": [],
            },
            "arena_coop_event": {
                "name": "围攻光明顶",
                "description": "群侠共斗",
                "guest_limit_per_entry": 5,
                "player_limit": 4,
                "rules": [],
            },
            "arena_wheel_event": {
                "name": "车轮战",
                "description": "轮番对决",
                "guest_limit_per_entry": 5,
                "player_limit": 4,
                "rules": [],
            },
            "remaining_daily": 3,
            "can_afford_registration": True,
            "registration_silver_cost": 1000,
            "max_guests_per_entry": 5,
            "available_guests": guests,
            "selected_guest_ids": [],
        },
    )
elif view == "arena_rings":
    request = RequestFactory().get("/gameplay/arena/rings/")
    request.user = mock_user
    request.resolver_match = Obj(url_name="arena_rings", view_name="gameplay:arena_rings")
    html = render_to_string(
        "gameplay/arena/rings.html",
        {
            "request": request,
            "user": mock_user,
            "manor": mock_user.manor,
            "csrf_token": "fixture-csrf",
            "arena_tabs": build_arena_tabs("ring"),
            "show_arena_hero_card": False,
            "ring_rules": {"max_guests": 5, "daily_challenges": 5, "max_tenure_challenges": 3},
            "ring_daily": {"challenges": 0},
            "ring_rows": [],
            "ring_tenure_hours": 12,
            "ring_return_minutes": 30,
        },
    )
elif view == "arena_events":
    request = RequestFactory().get("/gameplay/arena/events/")
    request.user = mock_user
    request.resolver_match = Obj(url_name="arena_events", view_name="gameplay:arena_events")
    html = render_to_string(
        "gameplay/arena/events.html",
        {
            "request": request,
            "user": mock_user,
            "manor": mock_user.manor,
            "csrf_token": "fixture-csrf",
            "arena_tabs": build_arena_tabs("events"),
            "show_arena_hero_card": False,
            "ring_history_groups": [],
            "running_tournament_card_rows": [],
            "running_coop_card_rows": [],
            "running_wheel_card_rows": [],
            "completed_event_card_rows": [],
        },
    )
elif view == "arena_exchange":
    request = RequestFactory().get("/gameplay/arena/exchange/")
    request.user = mock_user
    request.resolver_match = Obj(url_name="arena_exchange_page", view_name="gameplay:arena_exchange_page")
    html = render_to_string(
        "gameplay/arena/exchange.html",
        {
            "request": request,
            "user": mock_user,
            "manor": mock_user.manor,
            "csrf_token": "fixture-csrf",
            "arena_tabs": build_arena_tabs("exchange"),
            "show_arena_hero_card": False,
            "chunqiu_coin_exchange": {
                "can_exchange": True,
                "exchange_rate": 100,
                "daily_limit": 10,
                "max_quantity": 10,
            },
            "reward_rows": [],
        },
    )
elif view == "raid":
    request = RequestFactory().get("/gameplay/raid/2/")
    request.user = mock_user
    request.resolver_match = Obj(url_name="raid_config", view_name="gameplay:raid_config")
    html = render_to_string(
        "gameplay/raid_config.html",
        {
            "request": request,
            "user": mock_user,
            "csrf_token": "fixture-csrf",
            "target_manor": Obj(id=2, display_name="凌霄铁骑庄园", coordinate_x=45, coordinate_y=88),
            "target_info": {
                "region_display": "中原",
                "distance": 18.5,
                "travel_time": 120,
                "travel_route_seconds": 120,
                "travel_region_factor": 1.0,
                "is_protected": False,
            },
            "can_attack": True,
            "max_squad_size": 5,
            "pvp_time_scale_multiplier": 1.0,
            "available_guests": guests,
            "player_troops": [
                {"key": "sword", "name": "重甲步兵", "count": 1500, "manor_count": 1000, "bank_count": 500},
            ],
        },
    )
else:
    raise ValueError(f"Unsupported view fixture: {view}")

document = BeautifulSoup(html, "html.parser")
for element in document.select("script, link"):
    element.decompose()
print(document)
