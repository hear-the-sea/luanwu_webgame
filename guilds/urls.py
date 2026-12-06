# guilds/urls.py

from django.urls import path

from .views.announcement import announcement_list, create_announcement
from .views.contribution import contribution_ranking, donate_resource, donation_logs, resource_logs
from .views.core import create_guild, guild_detail, guild_hall, guild_info, guild_list, guild_search
from .views.hero_pool import (
    hero_pool_guest_detail,
    hero_pool_page,
    hero_pool_remove,
    hero_pool_submit,
    lineup_add,
    lineup_remove,
)
from .views.membership import (
    application_list,
    apply_to_guild,
    appoint_admin,
    approve_application,
    demote_admin,
    disband_guild,
    kick_member,
    leave_guild,
    member_list,
    reject_application,
    transfer_leadership,
    upgrade_guild,
)
from .views.missions import donate_troops, launch_mission, missions, refresh_mission_runs_api, retreat_mission
from .views.pvp import launch_guild_raid, pvp_page, refresh_pvp_activity_api, retreat_guild_raid
from .views.technology import reset_technology_route, select_technology_route, technology_list, upgrade_technology
from .views.warehouse import (
    add_exchange_whitelist_view,
    approve_exchange_request_view,
    cancel_exchange_request_view,
    exchange_item,
    exchange_logs,
    exchange_request_list,
    recruit_cavalry,
    reject_exchange_request_view,
    remove_exchange_whitelist_view,
    warehouse,
)
from .views.weekly_boss import attack_weekly_boss, weekly_boss_page

app_name = "guilds"

urlpatterns = [
    # 帮会大厅
    path("", guild_hall, name="hall"),
    # 帮会列表与搜索
    path("list/", guild_list, name="list"),
    path("search/", guild_search, name="search"),
    # 创建帮会
    path("create/", create_guild, name="create"),
    # 帮会详情
    path("<int:guild_id>/", guild_detail, name="detail"),
    path("<int:guild_id>/info/", guild_info, name="info"),
    # 申请与审批
    path("<int:guild_id>/apply/", apply_to_guild, name="apply"),
    path("applications/", application_list, name="applications"),
    path("application/<int:app_id>/approve/", approve_application, name="approve_application"),
    path("application/<int:app_id>/reject/", reject_application, name="reject_application"),
    # 成员管理
    path("members/", member_list, name="members"),
    path("member/<int:member_id>/kick/", kick_member, name="kick_member"),
    path("member/<int:member_id>/appoint/", appoint_admin, name="appoint_admin"),
    path("member/<int:member_id>/demote/", demote_admin, name="demote_admin"),
    path("member/<int:member_id>/transfer/", transfer_leadership, name="transfer_leadership"),
    path("leave/", leave_guild, name="leave"),
    # 门客池
    path("hero-pool/", hero_pool_page, name="hero_pool"),
    path("hero-pool/guest/<int:pool_entry_id>/", hero_pool_guest_detail, name="hero_pool_guest_detail"),
    path("hero-pool/submit/", hero_pool_submit, name="hero_pool_submit"),
    path("hero-pool/remove/", hero_pool_remove, name="hero_pool_remove"),
    path("hero-pool/lineup/add/", lineup_add, name="lineup_add"),
    path("hero-pool/lineup/remove/", lineup_remove, name="lineup_remove"),
    # 帮会任务与护院池
    path("missions/", missions, name="missions"),
    path("boss/", weekly_boss_page, name="weekly_boss"),
    path("boss/attack/", attack_weekly_boss, name="weekly_boss_attack"),
    path("api/missions/refresh/", refresh_mission_runs_api, name="refresh_mission_runs_api"),
    path("missions/launch/", launch_mission, name="mission_launch"),
    path("missions/retreat/", retreat_mission, name="mission_retreat"),
    path("missions/donate-troops/", donate_troops, name="donate_troops"),
    # 帮会 PVP
    path("pvp/", pvp_page, name="pvp"),
    path("api/pvp/refresh/", refresh_pvp_activity_api, name="refresh_pvp_activity_api"),
    path("pvp/launch/", launch_guild_raid, name="pvp_launch"),
    path("pvp/retreat/", retreat_guild_raid, name="pvp_retreat"),
    # 帮会升级
    path("upgrade/", upgrade_guild, name="upgrade"),
    path("disband/", disband_guild, name="disband"),
    # 贡献系统
    path("donate/", donate_resource, name="donate"),
    path("contribution/ranking/", contribution_ranking, name="contribution_ranking"),
    # 科技系统
    path("technology/", technology_list, name="technology"),
    path("technology/routes/<str:route_key>/select/", select_technology_route, name="select_technology_route"),
    path("technology/routes/<str:route_key>/reset/", reset_technology_route, name="reset_technology_route"),
    path("technology/<str:tech_key>/upgrade/", upgrade_technology, name="upgrade_tech"),
    # 仓库与兑换
    path("warehouse/", warehouse, name="warehouse"),
    path("warehouse/approvals/", exchange_request_list, name="exchange_requests"),
    path("warehouse/whitelist/add/", add_exchange_whitelist_view, name="add_exchange_whitelist"),
    path("warehouse/whitelist/remove/", remove_exchange_whitelist_view, name="remove_exchange_whitelist"),
    path(
        "warehouse/approvals/<int:request_id>/approve/",
        approve_exchange_request_view,
        name="approve_exchange_request",
    ),
    path(
        "warehouse/approvals/<int:request_id>/reject/",
        reject_exchange_request_view,
        name="reject_exchange_request",
    ),
    path(
        "warehouse/approvals/<int:request_id>/cancel/",
        cancel_exchange_request_view,
        name="cancel_exchange_request",
    ),
    path("warehouse/cavalry/recruit/", recruit_cavalry, name="recruit_cavalry"),
    path("warehouse/<str:item_key>/exchange/", exchange_item, name="exchange_item"),
    path("warehouse/logs/", exchange_logs, name="exchange_logs"),
    # 公告
    path("announcements/", announcement_list, name="announcements"),
    path("announcement/create/", create_announcement, name="create_announcement"),
    # 日志
    path("logs/donation/", donation_logs, name="donation_logs"),
    path("logs/resource/", resource_logs, name="resource_logs"),
]
