import pytest

import gameplay.services.resources as resource_service
from gameplay.services.manor.core import ensure_manor, project_manor_activity_for_read


@pytest.mark.django_db
def test_project_manor_activity_for_read_runs_resource_projection_only(django_user_model, settings, monkeypatch):
    user = django_user_model.objects.create_user(username="player_project_activity_read", password="pass12345")
    manor = ensure_manor(user)

    settings.MANOR_STATE_REFRESH_MIN_INTERVAL_SECONDS = 0

    calls = {"project": 0, "mission": 0, "scout": 0, "raid": 0, "arena": 0}
    monkeypatch.setattr(
        "gameplay.services.resources.project_resource_production_for_read",
        lambda _manor: calls.__setitem__("project", calls["project"] + 1),
    )
    monkeypatch.setattr(
        "gameplay.services.missions.refresh_mission_runs",
        lambda _manor, prefer_async=False: calls.__setitem__("mission", calls["mission"] + 1),
    )
    monkeypatch.setattr(
        "gameplay.services.raid.refresh_scout_records",
        lambda _manor, prefer_async=False: calls.__setitem__("scout", calls["scout"] + 1),
    )
    monkeypatch.setattr(
        "gameplay.services.raid.refresh_raid_runs",
        lambda _manor, prefer_async=False: calls.__setitem__("raid", calls["raid"] + 1),
    )
    monkeypatch.setattr(
        "gameplay.services.arena.core.refresh_arena_activity",
        lambda _manor, now=None: calls.__setitem__("arena", calls["arena"] + 1),
    )

    project_manor_activity_for_read(manor)

    assert calls == {"project": 1, "mission": 0, "scout": 0, "raid": 0, "arena": 0}


@pytest.mark.django_db
def test_project_resource_production_for_read_does_not_refresh_work_assignments(django_user_model, monkeypatch):
    user = django_user_model.objects.create_user(username="player_project_resource_read", password="pass12345")
    manor = ensure_manor(user)

    calls = {"resource": 0, "work": 0}
    monkeypatch.setattr(
        "gameplay.services.resources.sync_resource_production",
        lambda _manor, persist=False: calls.__setitem__("resource", calls["resource"] + 1),
    )
    monkeypatch.setattr(
        "gameplay.services.work.refresh_work_assignments",
        lambda _manor: calls.__setitem__("work", calls["work"] + 1),
    )

    resource_service.project_resource_production_for_read(manor)

    assert calls == {"resource": 1, "work": 0}
