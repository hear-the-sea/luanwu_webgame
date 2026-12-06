from __future__ import annotations

from datetime import date, datetime

from django.utils import timezone

from guilds.models import GuildMember


def test_guild_member_reset_defaults_are_local_dates():
    member = GuildMember(guild_id=1, user_id=1)

    for field_name in ("weekly_reset_at", "daily_donation_reset_at", "daily_exchange_reset_at"):
        value = getattr(member, field_name)
        assert type(value) is date
        assert not isinstance(value, datetime)
        assert value == timezone.localdate()


def test_reset_daily_limits_saves_with_explicit_update_fields(django_user_model, db):
    from datetime import timedelta

    from gameplay.services.manor.core import ensure_manor
    from guilds.models import Guild

    user = django_user_model.objects.create_user(username="gm_reset_fields", password="pass12345")
    ensure_manor(user)
    guild = Guild.objects.create(name="显式字段帮", founder=user, is_active=True)
    yesterday = timezone.localdate() - timedelta(days=1)
    member = GuildMember.objects.create(
        guild=guild,
        user=user,
        current_contribution=10,
        daily_donation_silver=5000,
        daily_donation_reset_at=yesterday,
        daily_exchange_count=3,
        daily_exchange_reset_at=yesterday,
    )

    # 模拟并发更新 current_contribution，reset_daily_limits 不得将其回写覆盖
    GuildMember.objects.filter(pk=member.pk).update(current_contribution=999)
    member.reset_daily_limits()

    member.refresh_from_db()
    assert member.current_contribution == 999
    assert member.daily_donation_silver == 0
    assert member.daily_exchange_count == 0
    assert member.daily_donation_reset_at == timezone.localdate()
    assert member.daily_exchange_reset_at == timezone.localdate()
