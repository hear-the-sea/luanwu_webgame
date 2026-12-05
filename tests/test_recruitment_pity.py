"""招募保底的边界、批次顺序与事务一致性。"""

import random
from dataclasses import replace
from types import SimpleNamespace

import pytest
from django.utils import timezone

from core.config import RECRUITMENT
from gameplay.services.manor.core import ensure_manor
from guests.models import (
    GuestRarity,
    GuestRecruitment,
    GuestTemplate,
    RecruitmentCandidate,
    RecruitmentPity,
    RecruitmentPool,
)
from guests.services import recruitment, recruitment_candidates, recruitment_templates
from guests.services.recruitment_pity import apply_candidate_pity


def _template(rarity, pk):
    return SimpleNamespace(rarity=rarity, id=pk)


def _draw(template, pity, *, purple=(), orange=(), excluded=()):
    return apply_candidate_pity(
        template,
        pity=pity,
        templates_by_rarity={GuestRarity.PURPLE: list(purple), GuestRarity.ORANGE: list(orange)},
        excluded_ids=set(excluded),
        rng=random.Random(7),
    )


def test_purple_pity_triggers_on_threshold_candidate_only():
    assert RECRUITMENT.PURPLE_PITY_LIMIT == 5000
    common = _template(GuestRarity.GRAY, 1)
    reward = _template(GuestRarity.PURPLE, 2)
    pity = SimpleNamespace(purple_misses=4998, orange_misses=7999)

    assert _draw(common, pity, purple=[reward]) == (common, "")
    assert (pity.purple_misses, pity.orange_misses) == (4999, 0)
    assert _draw(common, pity, purple=[reward]) == (reward, GuestRarity.PURPLE)
    assert (pity.purple_misses, pity.orange_misses) == (0, 0)


def test_orange_pity_is_disabled_even_when_legacy_counter_is_high():
    common = _template(GuestRarity.GRAY, 1)
    orange = _template(GuestRarity.ORANGE, 3)
    pity = SimpleNamespace(purple_misses=10, orange_misses=9999)

    assert _draw(common, pity, orange=[orange]) == (common, "")
    assert (pity.purple_misses, pity.orange_misses) == (11, 0)


@pytest.mark.parametrize("rarity", [GuestRarity.PURPLE, GuestRarity.ORANGE])
def test_natural_high_rarity_resets_purple_counter(rarity):
    pity = SimpleNamespace(purple_misses=123, orange_misses=455)
    template = _template(rarity, 1)
    assert _draw(template, pity) == (template, "")
    assert (pity.purple_misses, pity.orange_misses) == (0, 0)


def test_purple_pity_does_not_promote_into_orange_when_purple_pool_is_exhausted():
    pity = SimpleNamespace(purple_misses=4999, orange_misses=7999)
    common = _template(GuestRarity.GRAY, 1)
    purple = _template(GuestRarity.PURPLE, 2)
    orange = _template(GuestRarity.ORANGE, 3)

    for _ in range(3):
        assert _draw(common, pity, purple=[purple], orange=[orange], excluded=[2]) == (common, "")
        assert (pity.purple_misses, pity.orange_misses) == (5000, 0)

    assert _draw(common, pity, purple=[purple], orange=[orange]) == (purple, GuestRarity.PURPLE)
    assert (pity.purple_misses, pity.orange_misses) == (0, 0)


def test_purple_pity_preserves_natural_orange_draw():
    pity = SimpleNamespace(purple_misses=4999, orange_misses=10)
    orange = _template(GuestRarity.ORANGE, 3)
    assert _draw(orange, pity, purple=[_template(GuestRarity.PURPLE, 2)]) == (orange, GuestRarity.PURPLE)
    assert (pity.purple_misses, pity.orange_misses) == (0, 0)


@pytest.fixture
def pity_world(db, django_user_model, monkeypatch):
    # 只创建本组测试需要的三个模板，不导入完整门客资料库。
    manor = ensure_manor(django_user_model.objects.create_user(username="pity_player"))
    other_manor = ensure_manor(django_user_model.objects.create_user(username="pity_other_player"))
    pools = [
        RecruitmentPool.objects.create(key=f"pity_pool_{index}", name=f"保底池{index}", cost={}, draw_count=3)
        for index in range(2)
    ]
    templates = {
        rarity: [
            GuestTemplate.objects.create(
                key=f"pity_{rarity}",
                name=f"保底{rarity}",
                archetype="civil",
                rarity=rarity,
            )
        ]
        for rarity in (GuestRarity.GRAY, GuestRarity.PURPLE, GuestRarity.ORANGE)
    }
    monkeypatch.setattr(recruitment_templates, "_get_recruitable_templates_by_rarity", lambda **_kwargs: templates)
    monkeypatch.setattr(recruitment_templates, "_get_hermit_templates", lambda: [])
    monkeypatch.setattr(
        recruitment_templates,
        "choose_template_from_entries",
        lambda *_args, **_kwargs: templates[GuestRarity.GRAY][0],
    )
    return SimpleNamespace(manor=manor, other_manor=other_manor, pools=pools, templates=templates)


def test_batch_continues_counting_after_threshold_candidate(pity_world):
    world = pity_world
    RecruitmentPity.objects.create(manor=world.manor, purple_misses=4999, orange_misses=4500)
    candidates = recruitment._build_recruitment_candidates(
        world.manor,
        world.pools[0],
        seed=7,
        total_draw_count=3,
    )
    assert [entry.rarity for entry in candidates] == ["purple", "gray", "gray"]
    assert [entry.pity_rarity for entry in candidates] == ["purple", "", ""]
    pity = RecruitmentPity.objects.get(manor=world.manor)
    assert (pity.purple_misses, pity.orange_misses) == (2, 0)
    assert RecruitmentCandidate.objects.get(pk=candidates[0].pk).pity_rarity == "purple"


def test_same_batch_never_reuses_its_non_repeatable_pity_reward(pity_world, monkeypatch):
    world = pity_world
    monkeypatch.setattr(
        "guests.services.recruitment_pity.RECRUITMENT",
        replace(RECRUITMENT, PURPLE_PITY_LIMIT=1),
    )
    candidates = recruitment._build_recruitment_candidates(
        world.manor,
        world.pools[0],
        seed=7,
        total_draw_count=3,
    )
    assert [entry.rarity for entry in candidates] == ["purple", "gray", "gray"]
    assert [entry.pity_rarity for entry in candidates] == ["purple", "", ""]
    pity = RecruitmentPity.objects.get(manor=world.manor)
    assert (pity.purple_misses, pity.orange_misses) == (1, 0)


def test_progress_persists_across_pools_and_is_isolated_per_account(pity_world):
    world = pity_world
    RecruitmentPity.objects.create(manor=world.manor, purple_misses=4998, orange_misses=7998)
    first = recruitment._build_recruitment_candidates(
        world.manor,
        world.pools[0],
        seed=7,
        total_draw_count=1,
    )
    assert first[0].rarity == "gray"
    other = recruitment._build_recruitment_candidates(
        world.other_manor,
        world.pools[1],
        seed=7,
        total_draw_count=2,
    )
    assert [entry.rarity for entry in other] == ["gray", "gray"]
    second = recruitment._build_recruitment_candidates(
        world.manor,
        world.pools[1],
        seed=7,
        total_draw_count=1,
    )
    assert (second[0].rarity, second[0].pity_rarity) == ("purple", "purple")
    own_pity = RecruitmentPity.objects.get(manor=world.manor)
    other_pity = RecruitmentPity.objects.get(manor=world.other_manor)
    assert (own_pity.purple_misses, own_pity.orange_misses) == (0, 0)
    assert (other_pity.purple_misses, other_pity.orange_misses) == (2, 0)


@pytest.mark.parametrize("already_has_progress", [False, True])
def test_failed_batch_rolls_back_progress_and_keeps_existing_candidates(pity_world, monkeypatch, already_has_progress):
    world = pity_world
    if already_has_progress:
        RecruitmentPity.objects.create(manor=world.manor, purple_misses=4999, orange_misses=7999)
    gray = world.templates[GuestRarity.GRAY][0]
    original = RecruitmentCandidate.objects.create(
        manor=world.manor,
        pool=world.pools[0],
        template=gray,
        display_name="原有候选",
        rarity=gray.rarity,
        archetype=gray.archetype,
    )
    persist = recruitment_candidates.persist_candidate_batch

    def persist_then_fail(**kwargs):
        persist(**kwargs)
        raise RuntimeError("simulated persistence failure")

    monkeypatch.setattr(recruitment_candidates, "persist_candidate_batch", persist_then_fail)
    with pytest.raises(RuntimeError, match="simulated persistence failure"):
        recruitment._build_recruitment_candidates(world.manor, world.pools[0], seed=7, total_draw_count=2)
    assert list(RecruitmentCandidate.objects.filter(manor=world.manor).values_list("pk", flat=True)) == [original.pk]
    if already_has_progress:
        pity = RecruitmentPity.objects.get(manor=world.manor)
        assert (pity.purple_misses, pity.orange_misses) == (4999, 7999)
    else:
        assert not RecruitmentPity.objects.filter(manor=world.manor).exists()


def test_repeated_async_finalization_counts_candidates_once(pity_world):
    world = pity_world
    now = timezone.now()
    task = GuestRecruitment.objects.create(
        manor=world.manor,
        pool=world.pools[0],
        cost={},
        draw_count=3,
        duration_seconds=30,
        seed=7,
        complete_at=now,
    )
    assert recruitment.finalize_guest_recruitment(task, now=now) is True
    assert recruitment.finalize_guest_recruitment(task, now=now) is False
    assert recruitment.finalize_guest_recruitment(GuestRecruitment.objects.get(pk=task.pk), now=now) is False
    pity = RecruitmentPity.objects.get(manor=world.manor)
    assert (pity.purple_misses, pity.orange_misses) == (3, 0)
    assert RecruitmentCandidate.objects.filter(manor=world.manor).count() == 3
    task.refresh_from_db()
    assert task.status == GuestRecruitment.Status.COMPLETED
    assert task.result_count == 3
