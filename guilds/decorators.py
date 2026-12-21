"""
帮会视图装饰器

安全说明：
这些装饰器仅做初步权限检查（快速失败），业务层必须在事务锁内重新验证权限。
装饰器检查与业务逻辑执行之间存在时间窗口，用户状态可能在此期间被并发修改。
"""

from functools import wraps
from typing import Callable

from django.contrib import messages
from django.shortcuts import redirect

from .models import GuildMember


def _get_active_guild_member(user):
    """在单次 JOIN 查询中加载活跃帮会成员及其帮会对象，同时兼容单测里的轻量 mock user。"""
    state = getattr(user, "_state", None)
    if state is not None and getattr(user, "pk", None):
        cached = state.fields_cache.get("guild_membership")
        if cached is not None:
            if not cached.is_active:
                return None
            # 若调用方之前未 select_related("guild")，这里仍按需补齐避免额外 N+1。
            if "guild" not in cached._state.fields_cache:
                refetched = GuildMember.objects.select_related("guild").filter(pk=cached.pk, is_active=True).first()
                return refetched
            return cached
        member = GuildMember.objects.select_related("guild").filter(user_id=user.pk, is_active=True).first()
        if member is not None:
            state.fields_cache["guild_membership"] = member
        return member

    if not hasattr(user, "guild_membership") or not user.guild_membership.is_active:
        return None
    return user.guild_membership


def require_guild_member(view_func: Callable) -> Callable:
    """
    装饰器：要求用户必须是活跃帮会成员

    在视图函数中，可通过 request.guild_member 获取成员对象

    安全注意：此装饰器仅做初步检查，业务层必须在事务锁内重新验证成员状态，
    防止 TOCTOU（Time-of-Check-Time-of-Use）竞态条件。

    用法:
        @login_required
        @require_guild_member
        def my_view(request):
            member = request.guild_member
            guild = member.guild
            ...
    """

    @wraps(view_func)
    def wrapped(request, *args, **kwargs):
        member = _get_active_guild_member(request.user)
        if member is None:
            messages.error(request, "你不在帮会中")
            return redirect("guilds:hall")
        # 将成员对象附加到 request 上，方便视图使用
        # 注意：业务层应使用 select_for_update 重新获取最新状态
        request.guild_member = member
        return view_func(request, *args, **kwargs)

    return wrapped


def require_guild_manager(view_func: Callable) -> Callable:
    """
    装饰器：要求用户必须是帮会管理员或帮主

    在视图函数中，可通过 request.guild_member 获取成员对象

    安全注意：此装饰器仅做初步检查，业务层必须在事务锁内重新验证权限，
    防止 TOCTOU（Time-of-Check-Time-of-Use）竞态条件。

    用法:
        @login_required
        @require_guild_manager
        def my_view(request):
            member = request.guild_member  # 保证有管理权限
            ...
    """

    @wraps(view_func)
    def wrapped(request, *args, **kwargs):
        member = _get_active_guild_member(request.user)
        if member is None:
            messages.error(request, "你不在帮会中")
            return redirect("guilds:hall")
        if not member.can_manage:
            messages.error(request, "你没有管理权限")
            return redirect("guilds:detail", guild_id=member.guild_id)
        # 注意：业务层应使用 select_for_update 重新获取最新状态
        request.guild_member = member
        return view_func(request, *args, **kwargs)

    return wrapped


def require_guild_leader(view_func: Callable) -> Callable:
    """
    装饰器：要求用户必须是帮主

    在视图函数中，可通过 request.guild_member 获取成员对象

    安全注意：此装饰器仅做初步检查，业务层必须在事务锁内重新验证权限，
    防止 TOCTOU（Time-of-Check-Time-of-Use）竞态条件。

    用法:
        @login_required
        @require_guild_leader
        def my_view(request):
            member = request.guild_member  # 保证是帮主
            ...
    """

    @wraps(view_func)
    def wrapped(request, *args, **kwargs):
        member = _get_active_guild_member(request.user)
        if member is None:
            messages.error(request, "你不在帮会中")
            return redirect("guilds:hall")
        if not member.is_leader:
            messages.error(request, "只有帮主可以执行此操作")
            return redirect("guilds:detail", guild_id=member.guild_id)
        # 注意：业务层应使用 select_for_update 重新获取最新状态
        request.guild_member = member
        return view_func(request, *args, **kwargs)

    return wrapped
