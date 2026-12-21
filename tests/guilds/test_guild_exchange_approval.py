from __future__ import annotations

import pytest
from django.test import Client
from django.urls import reverse

from core.exceptions import GuildPermissionError, GuildWarehouseError
from gameplay.models import InventoryItem, ItemTemplate, Message
from gameplay.services.manor.core import ensure_manor
from guilds.models import Guild, GuildExchangeLog, GuildExchangeRequest, GuildMember, GuildWarehouse
from guilds.services import guild as guild_service
from guilds.services import member as member_service
from guilds.services.exchange_requests import (
    approve_exchange_request,
    cancel_exchange_request,
    reject_exchange_request,
    submit_exchange_request,
)
from guilds.services.warehouse import get_warehouse_items

pytestmark = pytest.mark.django_db


@pytest.fixture
def approval_world(django_user_model):
    leader_user = django_user_model.objects.create_user(username="approval_leader", password="pass12345")
    admin_user = django_user_model.objects.create_user(username="approval_admin", password="pass12345")
    member_user = django_user_model.objects.create_user(username="approval_member", password="pass12345")
    other_member_user = django_user_model.objects.create_user(username="approval_other_member", password="pass12345")
    outsider_leader_user = django_user_model.objects.create_user(username="approval_outsider", password="pass12345")

    ensure_manor(leader_user)
    ensure_manor(admin_user)
    member_manor = ensure_manor(member_user)
    other_manor = ensure_manor(other_member_user)
    ensure_manor(outsider_leader_user)

    guild = Guild.objects.create(name="审批帮会", founder=leader_user, silver=5000, is_active=True)
    leader = GuildMember.objects.create(guild=guild, user=leader_user, position="leader", current_contribution=5000)
    admin = GuildMember.objects.create(guild=guild, user=admin_user, position="admin", current_contribution=5000)
    member = GuildMember.objects.create(guild=guild, user=member_user, position="member", current_contribution=1000)
    other_member = GuildMember.objects.create(
        guild=guild, user=other_member_user, position="member", current_contribution=1000
    )

    other_guild = Guild.objects.create(name="外帮测试", founder=outsider_leader_user, is_active=True)
    outsider = GuildMember.objects.create(guild=other_guild, user=outsider_leader_user, position="leader")
    from datetime import timedelta

    from django.utils import timezone

    eligible_joined_at = timezone.now() - timedelta(hours=73)
    GuildMember.objects.filter(pk__in=[leader.pk, admin.pk, member.pk, other_member.pk, outsider.pk]).update(
        joined_at=eligible_joined_at
    )
    for row in (leader, admin, member, other_member, outsider):
        row.refresh_from_db()

    ItemTemplate.objects.get_or_create(
        key="approval_item_a",
        defaults={"name": "秘境奇珍", "effect_type": ItemTemplate.EffectType.TOOL, "is_usable": True},
    )
    ItemTemplate.objects.get_or_create(
        key="approval_item_b",
        defaults={"name": "玄铁秘匣", "effect_type": ItemTemplate.EffectType.TOOL, "is_usable": True},
    )
    GuildWarehouse.objects.create(guild=guild, item_key="approval_item_a", quantity=2, contribution_cost=600)
    GuildWarehouse.objects.create(guild=guild, item_key="approval_item_b", quantity=2, contribution_cost=500)

    return {
        "guild": guild,
        "other_guild": other_guild,
        "leader": leader,
        "admin": admin,
        "member": member,
        "other_member": other_member,
        "outsider": outsider,
        "member_manor": member_manor,
        "other_manor": other_manor,
    }


def test_submit_reserve_approve_flow_grants_item_and_records_reviewer(
    approval_world, django_capture_on_commit_callbacks
):
    guild = approval_world["guild"]
    admin = approval_world["admin"]
    member = approval_world["member"]
    member_manor = approval_world["member_manor"]

    req = submit_exchange_request(member, "approval_item_a", 1, note="打周本急用")
    assert req.status == "pending"
    assert req.contribution_cost == 600
    assert req.note == "打周本急用"

    # 提交后尚未扣库存与贡献，但仓库列表展示预占与重复申请禁用
    member.refresh_from_db()
    assert member.current_contribution == 1000
    assert GuildWarehouse.objects.get(guild=guild, item_key="approval_item_a").quantity == 2

    items_data = get_warehouse_items(guild, member=member)
    assert items_data["reserved_contribution"] == 600
    assert items_data["available_contribution"] == 400
    by_key = {item.item_key: item for item in items_data["items"]}
    assert by_key["approval_item_a"].has_pending_request is True
    assert by_key["approval_item_a"].can_exchange is False
    assert by_key["approval_item_b"].can_exchange is False  # 可用贡献仅 400 < 500

    # 同一物品不可重复提交 pending；超可用贡献也不能再申第二件
    with pytest.raises(GuildWarehouseError, match="等待审批"):
        submit_exchange_request(member, "approval_item_a", 1)
    with pytest.raises(GuildWarehouseError, match="贡献度不足"):
        submit_exchange_request(member, "approval_item_b", 1)

    # 管理员审核通过 -> 扣贡献、扣库存、发物品、记日志和系统消息
    with django_capture_on_commit_callbacks(execute=True):
        approved = approve_exchange_request(req, admin.user)
    assert approved.status == "approved"
    assert approved.reviewed_by == admin.user
    assert approved.reviewed_at is not None

    member.refresh_from_db()
    assert member.current_contribution == 400
    assert member.daily_exchange_count == 1
    assert GuildWarehouse.objects.get(guild=guild, item_key="approval_item_a").quantity == 1
    assert InventoryItem.objects.get(manor=member_manor, template__key="approval_item_a").quantity == 1
    log = GuildExchangeLog.objects.get(guild=guild, member=member, item_key="approval_item_a")
    assert log.reviewed_by == admin.user
    assert log.contribution_cost == 600
    assert Message.objects.filter(manor=member_manor, title="帮会领用申请已通过").exists()


def test_reject_and_cancel_release_reserved_contribution(approval_world, django_capture_on_commit_callbacks):
    guild = approval_world["guild"]
    leader = approval_world["leader"]
    member = approval_world["member"]
    member_manor = approval_world["member_manor"]

    req_a = submit_exchange_request(member, "approval_item_a", 1)
    with django_capture_on_commit_callbacks(execute=True):
        rejected = reject_exchange_request(req_a, leader.user, note="优先留给周本主力")
    assert rejected.status == "rejected"
    assert rejected.review_note == "优先留给周本主力"
    assert Message.objects.filter(manor=member_manor, title="帮会领用申请未通过").exists()

    # 拒绝后释放预占，成员可以继续申请其他物品，然后主动撤回
    req_b = submit_exchange_request(member, "approval_item_b", 1)
    assert get_warehouse_items(guild, member=member)["reserved_contribution"] == 500
    cancelled = cancel_exchange_request(req_b, member.user)
    assert cancelled.status == "cancelled"
    assert get_warehouse_items(guild, member=member)["reserved_contribution"] == 0


def test_competing_requests_for_last_item_block_second_approval(approval_world):
    guild = approval_world["guild"]
    leader = approval_world["leader"]
    member = approval_world["member"]
    other_member = approval_world["other_member"]

    GuildWarehouse.objects.filter(guild=guild, item_key="approval_item_a").update(quantity=1)
    req_1 = submit_exchange_request(member, "approval_item_a", 1)
    req_2 = submit_exchange_request(other_member, "approval_item_a", 1)

    approve_exchange_request(req_1, leader.user)
    with pytest.raises(GuildWarehouseError, match="物品不存在"):
        approve_exchange_request(req_2, leader.user)

    req_2.refresh_from_db()
    other_member.refresh_from_db()
    assert req_2.status == "pending"
    assert other_member.current_contribution == 1000


def test_permissions_and_cross_guild_isolation(approval_world):
    guild = approval_world["guild"]
    member = approval_world["member"]
    other_member = approval_world["other_member"]
    outsider = approval_world["outsider"]

    req = submit_exchange_request(member, "approval_item_a", 1)

    # 普通成员和外帮不能在服务层审批或撤回他人申请
    with pytest.raises(GuildPermissionError):
        approve_exchange_request(req, other_member.user)
    with pytest.raises(GuildPermissionError):
        reject_exchange_request(req, other_member.user, "no")
    with pytest.raises(GuildPermissionError):
        approve_exchange_request(req, outsider.user)
    with pytest.raises(GuildPermissionError):
        cancel_exchange_request(req, other_member.user)

    # 视图层跨帮 POST 返回 404，普通成员 POST 审批被管理装饰器拦截
    other_client = Client()
    assert other_client.login(username="approval_other_member", password="pass12345")
    resp_member_approve = other_client.post(reverse("guilds:approve_exchange_request", args=[req.id]))
    assert resp_member_approve.status_code == 302

    outsider_client = Client()
    assert outsider_client.login(username="approval_outsider", password="pass12345")
    resp_cross = outsider_client.post(reverse("guilds:approve_exchange_request", args=[req.id]))
    assert resp_cross.status_code == 404

    # 资产页与审批页渲染权限正确，且仓库页文案已统一为“帮会仓库”
    member_client = Client()
    assert member_client.login(username="approval_member", password="pass12345")
    wh_html = member_client.get(reverse("guilds:warehouse")).content.decode("utf-8")
    assert "帮会仓库" in wh_html
    assert "帮会资产" not in wh_html
    assert "我的申请（1）" in wh_html
    req_html = member_client.get(reverse("guilds:exchange_requests")).content.decode("utf-8")
    assert "我的领用申请" in req_html
    assert reverse("guilds:cancel_exchange_request", args=[req.id]) in req_html
    assert reverse("guilds:approve_exchange_request", args=[req.id]) not in req_html

    leader_client = Client()
    assert leader_client.login(username="approval_leader", password="pass12345")
    leader_req_html = leader_client.get(reverse("guilds:exchange_requests")).content.decode("utf-8")
    assert "领用审批" in leader_req_html
    assert reverse("guilds:approve_exchange_request", args=[req.id]) in leader_req_html
    assert reverse("guilds:reject_exchange_request", args=[req.id]) in leader_req_html
    assert GuildExchangeRequest.objects.filter(guild=guild, status="pending").count() == 1


def test_leave_kick_and_disband_cancel_pending_requests(approval_world):
    guild = approval_world["guild"]
    leader = approval_world["leader"]
    member = approval_world["member"]
    other_member = approval_world["other_member"]

    req_leave = submit_exchange_request(member, "approval_item_a", 1)
    member_service.leave_guild(member)
    req_leave.refresh_from_db()
    assert req_leave.status == "cancelled"

    req_kick = submit_exchange_request(other_member, "approval_item_b", 1)
    member_service.kick_member(other_member, leader.user)
    req_kick.refresh_from_db()
    assert req_kick.status == "cancelled"

    req_leader = submit_exchange_request(leader, "approval_item_a", 1)
    guild_service.disband_guild(guild, leader.user)
    req_leader.refresh_from_db()
    assert req_leader.status == "cancelled"
