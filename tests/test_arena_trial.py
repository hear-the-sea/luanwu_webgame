from __future__ import annotations

from datetime import timedelta
from pathlib import Path

import pytest
import yaml
from django.core.cache import cache
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from battle.models import BattleReport, TroopTemplate
from core.exceptions import ActionPointsInsufficientError, ArenaGuestSelectionError
from core.game_data.item_catalog import load_item_templates_payload
from gameplay.models import (
    ArenaTrialAttempt,
    ArenaTrialCycle,
    ArenaTrialProgress,
    BotProfile,
    InventoryItem,
    ItemTemplate,
    Message,
)
from gameplay.services.arena.trial_core import (
    apply_trial_attacker_bonuses_to_proxies,
    challenge_arena_trial_floor,
    get_or_create_active_trial_cycle,
    settle_due_arena_trial_cycles,
    sweep_arena_trial_floors,
)
from gameplay.services.arena.trial_rules import (
    MAX_MERGED_DEFENDER_ATTR_SCALE,
    compute_trial_ranking_rounds,
    load_arena_trial_rules,
    merge_trial_combat_modifiers,
)
from gameplay.services.battle_snapshots import build_full_hp_guest_snapshot_proxies
from gameplay.services.utils.messages import claim_message_attachments
from guests.models import Guest, GuestTemplate

pytestmark = pytest.mark.django_db

DATA_DIR = Path(__file__).resolve().parent.parent / "data"


def _collect_yaml_keys(node: object, out: set[str]) -> None:
    if isinstance(node, dict):
        if isinstance(node.get("key"), str) and node["key"].strip():
            out.add(node["key"].strip())
        for val in node.values():
            _collect_yaml_keys(val, out)
    elif isinstance(node, list):
        for item in node:
            _collect_yaml_keys(item, out)


def _load_guest_template_keys_from_yaml() -> set[str]:
    keys: set[str] = set()
    main_doc = yaml.safe_load((DATA_DIR / "guest_templates.yaml").read_text(encoding="utf-8"))
    _collect_yaml_keys(main_doc, keys)
    for path in sorted((DATA_DIR / "guests").glob("*.yaml")):
        doc = yaml.safe_load(path.read_text(encoding="utf-8"))
        _collect_yaml_keys(doc, keys)
    return keys


def _load_skill_keys_from_yaml() -> set[str]:
    doc = yaml.safe_load((DATA_DIR / "guest_skills.yaml").read_text(encoding="utf-8")) or {}
    return {
        str(entry["key"]).strip() for entry in (doc.get("skills") or []) if isinstance(entry, dict) and entry.get("key")
    }


def _load_item_names_from_yaml() -> dict[str, str]:
    doc = load_item_templates_payload((DATA_DIR / "item_templates.yaml")) or {}
    return {
        str(entry["key"]).strip(): str(entry.get("name") or "").strip()
        for entry in (doc.get("items") or [])
        if isinstance(entry, dict) and entry.get("key")
    }


def _load_troop_keys_from_yaml() -> set[str]:
    doc = yaml.safe_load((DATA_DIR / "troop_templates.yaml").read_text(encoding="utf-8")) or {}
    return {
        str(entry["key"]).strip() for entry in (doc.get("troops") or []) if isinstance(entry, dict) and entry.get("key")
    }


def _seed_trial_templates() -> None:
    rules = load_arena_trial_rules()
    guest_keys: set[str] = set()
    item_keys: set[str] = set()
    troop_keys: set[str] = set()
    for floor_cfg in rules["floors"]:
        item_keys.update((floor_cfg.get("first_clear_rewards") or {}).get("bound_items", {}).keys())
        for wave in floor_cfg.get("waves") or []:
            troop_keys.update((wave.get("defender_troops") or {}).keys())
            for g in wave.get("guests") or []:
                if isinstance(g, dict) and g.get("key"):
                    guest_keys.add(str(g["key"]))
    for tier in rules["ranking_rewards"]:
        item_keys.update((tier.get("bound_items") or {}).keys())

    for key in sorted(guest_keys):
        GuestTemplate.objects.get_or_create(
            key=key,
            defaults={
                "name": f"敌军-{key}",
                "archetype": "military",
                "rarity": "green",
                "base_attack": 80,
                "base_intellect": 60,
                "base_defense": 70,
                "base_agility": 70,
                "base_luck": 40,
                "base_hp": 900,
            },
        )
    item_names = _load_item_names_from_yaml()
    for key in sorted(item_keys):
        ItemTemplate.objects.get_or_create(
            key=key,
            defaults={
                "name": item_names.get(key) or f"道具-{key}",
                "effect_type": ItemTemplate.EffectType.TOOL,
            },
        )
    for key in sorted(troop_keys):
        TroopTemplate.objects.get_or_create(
            key=key,
            defaults={
                "name": f"护院-{key}",
                "base_attack": 12,
                "base_defense": 6,
                "base_hp": 45,
                "speed_bonus": 5,
            },
        )
    cache.clear()


def _create_strong_manor_guests(manor, *, count: int, prefix: str) -> list[Guest]:
    tpl, _ = GuestTemplate.objects.get_or_create(
        key=f"player_trial_hero_{prefix}",
        defaults={
            "name": f"演武名将-{prefix}",
            "archetype": "military",
            "rarity": "orange",
            "base_attack": 280,
            "base_intellect": 180,
            "base_defense": 220,
            "base_agility": 200,
            "base_luck": 120,
            "base_hp": 4500,
        },
    )
    guests: list[Guest] = []
    for idx in range(count):
        guests.append(
            Guest.objects.create(
                manor=manor,
                template=tpl,
                custom_name=f"{prefix}门客{idx + 1}",
                level=120,
                force=3200,
                intellect=1800,
                defense_stat=2400,
                agility=2200,
                luck=800,
                current_hp=15000,
            )
        )
    cache.clear()
    return guests


def test_arena_trial_yaml_catalog_integrity() -> None:
    rules = load_arena_trial_rules()
    floors = rules["floors"]
    assert [int(f["floor"]) for f in floors] == list(range(1, 36))

    expected_dark_sword_rewards = {
        31: {"dark_sword_force": 1},
        32: {"dark_sword_intellect": 1},
        33: {"dark_sword_defense": 1},
        34: {"dark_sword_agility": 1},
        35: {
            "arena_trial_relic_chest": 1,
            "xisuidan": 1,
            "yijinjing": 2,
            "chunqiu_coin": 3,
        },
    }

    all_guest_keys = _load_guest_template_keys_from_yaml()
    all_skill_keys = _load_skill_keys_from_yaml()
    all_item_names = _load_item_names_from_yaml()
    all_troop_keys = _load_troop_keys_from_yaml()

    for floor_cfg in floors:
        floor_no = int(floor_cfg["floor"])
        expected_teams = 1 if floor_no <= 15 else (2 if floor_no <= 25 else 3)
        assert int(floor_cfg["required_teams"]) == expected_teams
        assert bool(floor_cfg.get("is_boss_floor")) is (floor_no % 5 == 0)
        assert len(floor_cfg["waves"]) == expected_teams
        assert floor_cfg.get("feature_tag"), f"missing feature_tag at F{floor_no}"
        assert floor_cfg.get("mechanic_summary"), f"missing mechanic_summary at F{floor_no}"
        assert floor_cfg.get("counter_tip"), f"missing counter_tip at F{floor_no}"
        if floor_no in expected_dark_sword_rewards:
            assert (floor_cfg.get("first_clear_rewards") or {}).get("bound_items") == expected_dark_sword_rewards[
                floor_no
            ]
        if floor_no == 33:
            assert int(floor_cfg.get("max_guests_per_team") or 0) == 4
        if floor_no in (32, 34, 35):
            assert int(floor_cfg.get("max_rounds") or 0) > 0

        forbidden_gear_boxes = {"huashan_wulin_chest", "saiwai_equipment_box", "fengshen_equipment_box"}
        high_rarity_skill_boxes = {"civil_skill_book_box", "passive_skill_book_box"}
        bound_items_map = (floor_cfg.get("first_clear_rewards") or {}).get("bound_items") or {}
        if floor_no <= 30:
            assert not (
                set(bound_items_map.keys()) & forbidden_gear_boxes
            ), f"high-rarity gear box should not appear at F{floor_no}: {bound_items_map}"
            assert (
                "blue_to_purple_pill" not in bound_items_map
            ), f"blue_to_purple_pill should not be granted biweekly at F{floor_no}"
        if floor_no < 30:
            assert not (
                set(bound_items_map.keys()) & high_rarity_skill_boxes
            ), f"high-rarity skill box should not appear before F30 (F{floor_no}): {bound_items_map}"
        assert (
            "green_to_blue_pill" not in bound_items_map
        ), f"green_to_blue_pill should not be granted biweekly at F{floor_no}"
        if floor_no < 30:
            assert "xisuidan" not in bound_items_map
        if floor_no == 30:
            assert bound_items_map == {
                "yijinjing": 1,
                "xisuidan": 1,
                "passive_skill_book_box": 1,
                "arena_trial_relic_chest": 1,
                "chunqiu_coin": 2,
            }
        elif floor_no != 35:
            assert "arena_trial_relic_chest" not in bound_items_map

        for item_key in bound_items_map.keys():
            assert not item_key.startswith("guild_mechanism_blueprint_box_"), f"unexpected guild box {item_key!r}"
            assert item_key in all_item_names, f"missing item_templates key {item_key!r} at F{floor_no}"
            assert all_item_names[item_key] and all_item_names[item_key] != item_key

        for layer_label, layer in [
            ("floor", floor_cfg),
            *((f"wave{idx}", wave) for idx, wave in enumerate(floor_cfg["waves"], start=1)),
        ]:
            for scope, stat_map in (layer.get("attacker_bonuses") or {}).items():
                for stat_key, mult in stat_map.items():
                    assert 0.75 <= float(mult) <= 1.15, (
                        f"F{floor_no} {layer_label} attacker_bonuses.{scope}.{stat_key}={mult} "
                        "must stay within [0.75, 1.15]"
                    )

        # 不管几阵，我方增益统一配置在楼层级，不在波次级拆分差异化我方 Buff
        for wave_idx, wave in enumerate(floor_cfg["waves"], start=1):
            assert not (
                wave.get("attacker_bonuses") or {}
            ), f"F{floor_no} wave{wave_idx} must not define wave-level attacker_bonuses"

        for wave in floor_cfg["waves"]:
            for troop_key in (wave.get("defender_troops") or {}).keys():
                assert troop_key in all_troop_keys, f"missing troop_templates key {troop_key!r} at F{floor_no}"
            for g in wave.get("guests") or []:
                assert g["key"] in all_guest_keys, f"missing guest template key {g['key']!r} at F{floor_no}"
                for sk in g.get("skills") or []:
                    assert sk in all_skill_keys, f"missing skill key {sk!r} at F{floor_no}"

    for tier in rules["ranking_rewards"]:
        for item_key in (tier.get("bound_items") or {}).keys():
            assert not item_key.startswith("guild_mechanism_blueprint_box_"), f"unexpected guild box {item_key!r}"
            assert item_key in all_item_names
            assert all_item_names[item_key] and all_item_names[item_key] != item_key

    # 角斗币首通曲线保持非降平滑递增，避免高楼层断层膨胀
    normal_coins = [
        int((f.get("first_clear_rewards") or {}).get("arena_coins") or 0) for f in floors if not f.get("is_boss_floor")
    ]
    boss_coins = [
        int((f.get("first_clear_rewards") or {}).get("arena_coins") or 0) for f in floors if f.get("is_boss_floor")
    ]
    assert normal_coins == sorted(normal_coins)
    assert boss_coins == sorted(boss_coins)
    normal_silver = [
        int((f.get("first_clear_rewards") or {}).get("silver") or 0) for f in floors if not f.get("is_boss_floor")
    ]
    boss_silver = [
        int((f.get("first_clear_rewards") or {}).get("silver") or 0) for f in floors if f.get("is_boss_floor")
    ]
    assert normal_silver == sorted(normal_silver)
    assert boss_silver == sorted(boss_silver)
    assert sum(normal_coins) + sum(boss_coins) == 1800
    assert int(rules["cycle"]["ranking_min_floor"]) == 30
    assert int(rules["cycle"]["ranking_rounds_min_floor"]) == 26
    assert int(rules["cycle"]["sweep_max_floor"]) == 25
    assert int(rules["cycle"]["sweep_offset_floors"]) == 5
    assert int(rules["cycle"]["sweep_ap_cost_per_floor"]) == 5
    assert all(int(t.get("min_floor") or 0) == 30 for t in rules["ranking_rewards"])
    assert [int(t.get("arena_coins") or 0) for t in rules["ranking_rewards"]] == [400, 300, 200, 120, 60]


def test_arena_trial_progression_zero_injury_reclear_and_multiteam(manor_factory) -> None:
    _seed_trial_templates()
    manor, _user = manor_factory(username="trial_prog_user")
    guests = _create_strong_manor_guests(manor, count=6, prefix="prog")
    initial_hp_map = {g.pk: g.current_hp for g in guests}
    initial_coins = int(manor.arena_coins)
    initial_silver = int(manor.silver)

    # 不能跳层挑战第 3 层
    with pytest.raises(ArenaGuestSelectionError):
        challenge_arena_trial_floor(manor=manor, floor=3, team_guest_ids=[[guests[0].pk]])

    # 第 1 层 1 队首通
    attempt1 = challenge_arena_trial_floor(manor=manor, floor=1, team_guest_ids=[[guests[0].pk, guests[1].pk]])
    assert attempt1.passed is True
    assert attempt1.reward_summary["arena_coins"] > 0
    manor.refresh_from_db()
    assert manor.arena_coins == initial_coins + attempt1.reward_summary["arena_coins"]
    assert manor.silver == initial_silver + attempt1.reward_summary["silver"]

    # 零门客伤势：所有门客 HP 保持不变
    for g in guests[:2]:
        g.refresh_from_db()
        assert g.current_hp == initial_hp_map[g.pk]

    # 重打第 1 层不重复发首通奖励
    coins_after_f1 = int(manor.arena_coins)
    attempt1_reclear = challenge_arena_trial_floor(manor=manor, floor=1, team_guest_ids=[[guests[0].pk]])
    assert attempt1_reclear.passed is True
    assert attempt1_reclear.reward_summary == {}
    manor.refresh_from_db()
    assert manor.arena_coins == coins_after_f1

    # 通关第 5 层首领里程碑应发带绑定道具附件的奖励邮件
    cycle = get_or_create_active_trial_cycle()
    progress = ArenaTrialProgress.objects.get(cycle=cycle, manor=manor)
    progress.highest_cleared_floor = 4
    progress.claimed_floors = [1, 2, 3, 4]
    progress.save(update_fields=["highest_cleared_floor", "claimed_floors"])

    attempt5 = challenge_arena_trial_floor(manor=manor, floor=5, team_guest_ids=[[guests[0].pk, guests[1].pk]])
    assert attempt5.passed is True
    assert attempt5.reward_summary.get("bound_items")
    assert Message.objects.filter(manor=manor, kind=Message.Kind.REWARD, title__contains="第 5 层").exists()

    # 第 16 层需要 2 队且不能重复门客
    progress.highest_cleared_floor = 15
    progress.claimed_floors = list(range(1, 16))
    progress.save(update_fields=["highest_cleared_floor", "claimed_floors"])

    with pytest.raises(ArenaGuestSelectionError):
        challenge_arena_trial_floor(manor=manor, floor=16, team_guest_ids=[[guests[0].pk]])
    with pytest.raises(ArenaGuestSelectionError):
        challenge_arena_trial_floor(manor=manor, floor=16, team_guest_ids=[[guests[0].pk], [guests[0].pk]])

    attempt16 = challenge_arena_trial_floor(
        manor=manor,
        floor=16,
        team_guest_ids=[[guests[0].pk, guests[1].pk], [guests[2].pk, guests[3].pk]],
    )
    assert len(attempt16.battle_report_ids) == 2

    # 第 26 层需要 3 队不重复门客
    progress.highest_cleared_floor = 25
    progress.claimed_floors = list(range(1, 26))
    progress.save(update_fields=["highest_cleared_floor", "claimed_floors"])

    attempt26 = challenge_arena_trial_floor(
        manor=manor,
        floor=26,
        team_guest_ids=[[guests[0].pk], [guests[1].pk], [guests[2].pk]],
    )
    assert len(attempt26.battle_report_ids) == 3


def test_arena_trial_biweekly_settlement_excludes_bots_and_is_idempotent(manor_factory) -> None:
    from gameplay.selectors.arena.trial import get_arena_trial_page_context

    _seed_trial_templates()
    now = timezone.now()
    real_top, _ = manor_factory(username="trial_real_1")
    real_second, _ = manor_factory(username="trial_real_2")
    real_below, _ = manor_factory(username="trial_real_below_30")
    bot_manor, _ = manor_factory(username="trial_bot_1")

    BotProfile.objects.create(
        manor=bot_manor,
        prestige_band="mid",
        growth_seed=1,
        next_growth_at=now,
        abandon_at=now + timedelta(days=30),
        retire_at=now + timedelta(days=60),
    )

    cycle = get_or_create_active_trial_cycle(now=now)
    ArenaTrialProgress.objects.create(
        cycle=cycle, manor=bot_manor, highest_cleared_floor=35, total_clear_rounds=30, best_cleared_at=now
    )
    ArenaTrialProgress.objects.create(
        cycle=cycle, manor=real_top, highest_cleared_floor=32, total_clear_rounds=65, best_cleared_at=now
    )
    ArenaTrialProgress.objects.create(
        cycle=cycle, manor=real_second, highest_cleared_floor=30, total_clear_rounds=62, best_cleared_at=now
    )
    ArenaTrialProgress.objects.create(
        cycle=cycle, manor=real_below, highest_cleared_floor=29, total_clear_rounds=40, best_cleared_at=now
    )

    # 页面排行榜同样仅展示通关第 30 层及以上的真人玩家，29 层与 Bot 不上榜
    page_ctx = get_arena_trial_page_context(real_below, now=now)
    assert page_ctx["ranking_min_floor"] == 30
    assert [row["display_name"] for row in page_ctx["leaderboard_rows"]] == [
        real_top.display_name,
        real_second.display_name,
    ]
    assert all(tier["min_floor"] == 30 for tier in page_ctx["ranking_tiers"])

    cycle.ends_at = now - timedelta(minutes=5)
    cycle.save(update_fields=["ends_at"])

    settled = settle_due_arena_trial_cycles(now=now)
    assert settled == 1

    cycle.refresh_from_db()
    assert cycle.status == ArenaTrialCycle.Status.SETTLED

    p_top = ArenaTrialProgress.objects.get(cycle=cycle, manor=real_top)
    p_sec = ArenaTrialProgress.objects.get(cycle=cycle, manor=real_second)
    p_below = ArenaTrialProgress.objects.get(cycle=cycle, manor=real_below)
    p_bot = ArenaTrialProgress.objects.get(cycle=cycle, manor=bot_manor)

    # Bot 与未通关第 30 层玩家均被排除出榜单；real_top 第 1 名，real_second 第 2 名
    assert p_top.final_rank == 1 and p_top.ranking_reward_settled is True
    assert p_sec.final_rank == 2 and p_sec.ranking_reward_settled is True
    assert p_below.final_rank is None and p_below.ranking_reward_settled is False
    assert p_bot.final_rank is None and p_bot.ranking_reward_settled is False

    real_top.refresh_from_db()
    real_second.refresh_from_db()
    real_below.refresh_from_db()
    coins_top = int(real_top.arena_coins)
    coins_sec = int(real_second.arena_coins)
    assert coins_top == 400
    assert coins_sec == 300
    assert int(real_below.arena_coins) == 0
    assert Message.objects.filter(manor=real_below).count() == 0
    top_msg = Message.objects.get(manor=real_top, title__contains="第 1 名周期结算奖励")
    assert top_msg.attachments["bound_items"] == {
        "chunqiu_coin": 10,
        "xisuidan": 2,
        "xidianka": 3,
        "guest_rebirth_card": 1,
        "super_guest_disguise_card": 1,
    }
    for expected_txt in ("春秋币×10", "洗髓丹×2", "洗点卡×3", "门客重生卡×1", "超级门客易容卡×1"):
        assert expected_txt in top_msg.body
    for raw_key in (
        "chunqiu_coin",
        "xisuidan",
        "xidianka",
        "guest_rebirth_card",
        "super_guest_disguise_card",
    ):
        assert raw_key not in top_msg.body
    assert Message.objects.filter(manor=bot_manor).count() == 0

    # 幂等重跑
    assert settle_due_arena_trial_cycles(now=now) == 0
    real_top.refresh_from_db()
    assert int(real_top.arena_coins) == coins_top

    # 模拟阶段 B 中断：周期已 SETTLED 但第 2 名尚未发奖，重跑应仅补发第 2 名且 settled_count 保持 0
    p_sec.ranking_reward_settled = False
    p_sec.save(update_fields=["ranking_reward_settled"])
    assert settle_due_arena_trial_cycles(now=now) == 0
    real_top.refresh_from_db()
    real_second.refresh_from_db()
    p_sec.refresh_from_db()
    assert int(real_top.arena_coins) == coins_top
    assert int(real_second.arena_coins) == coins_sec + 300
    assert p_sec.ranking_reward_settled is True


def test_arena_trial_scaled_ai_guest_target_hp_override() -> None:
    import random

    from battle.combatants_pkg import build_scaled_ai_guests

    _seed_trial_templates()
    guests = build_scaled_ai_guests(
        [
            {"key": "task_cultivation_road_blade", "target_hp": 42000, "stat_scale": 0.65, "is_boss": True},
            {"key": "task_cultivation_valley_swordsman", "target_hp": 18500},
        ],
        level=75,
        stat_scale=0.80,
        hp_scale=1.0,
        rng=random.Random(1234),
    )
    assert guests[0].max_hp == 42000
    assert guests[0].current_hp == 42000
    assert getattr(guests[0], "_is_boss", False) is True
    assert guests[1].max_hp == 18500


def test_arena_trial_views_get_and_post(manor_factory) -> None:
    _seed_trial_templates()
    manor, user = manor_factory(username="trial_view_user")
    guests = _create_strong_manor_guests(manor, count=2, prefix="view")

    client = Client()
    client.force_login(user)

    resp_get = client.get(reverse("gameplay:arena_trial"))
    assert resp_get.status_code == 200
    body = resp_get.content.decode()
    assert "演武秘境" in body
    assert "static/js/arena-trial.js" in body
    assert "35 层秘境关卡、最佳成绩与最近战报" in body
    assert "at-floors-scroll" in body
    assert "at-col-action" not in body
    assert "最近挑战记录" not in body

    resp_post = client.post(
        reverse("gameplay:arena_trial_challenge"),
        {"floor": "1", "team_1_guests": [str(guests[0].pk), str(guests[1].pk)]},
    )
    assert resp_post.status_code == 302
    assert ArenaTrialAttempt.objects.filter(manor=manor, floor=1).exists()


def test_arena_trial_reclear_best_rounds_latest_reports_and_floor_selection(manor_factory) -> None:
    _seed_trial_templates()
    manor, user = manor_factory(username="trial_reclear_user")
    guests = _create_strong_manor_guests(manor, count=5, prefix="reclr")
    cycle = get_or_create_active_trial_cycle()
    progress = ArenaTrialProgress.objects.create(
        cycle=cycle,
        manor=manor,
        highest_cleared_floor=15,
        floor_best_rounds={"1": 7},
        total_clear_rounds=7,
        claimed_floors=list(range(1, 16)),
    )

    # 重打第 1 层应刷新更低回合记录并写入 improved_best，且不再重复发放首通奖励
    coins_before = int(manor.arena_coins)
    attempt1 = challenge_arena_trial_floor(manor=manor, floor=1, team_guest_ids=[[guests[0].pk, guests[1].pk]])
    assert attempt1.passed is True
    assert attempt1.total_rounds < 7
    assert attempt1.reward_summary["improved_best"] == {
        "previous_rounds": 7,
        "new_rounds": attempt1.total_rounds,
    }
    assert "arena_coins" not in attempt1.reward_summary
    manor.refresh_from_db()
    progress.refresh_from_db()
    assert int(manor.arena_coins) == coins_before
    assert progress.floor_best_rounds["1"] == attempt1.total_rounds

    # 通关双阵第 16 层后应保存全部 2 阵战报 ID
    attempt16 = challenge_arena_trial_floor(
        manor=manor,
        floor=16,
        team_guest_ids=[[guests[0].pk, guests[1].pk], [guests[2].pk, guests[3].pk]],
    )
    assert attempt16.passed is True
    assert len(attempt16.battle_report_ids) == 2

    client = Client()
    client.force_login(user)

    # ?floor=16 可切换选中第 16 层并看到双阵战报与最佳回合
    resp_f16 = client.get(f"{reverse('gameplay:arena_trial')}?floor=16")
    assert resp_f16.status_code == 200
    body_f16 = resp_f16.content.decode("utf-8")
    assert f"最佳 {attempt16.total_rounds} 回合" in body_f16
    for rid in attempt16.battle_report_ids:
        assert reverse("battle:report_detail", args=[rid]) in body_f16

    # 访问未解锁的 ?floor=35 应回退到默认待挑战层（第 17 层）
    resp_locked = client.get(f"{reverse('gameplay:arena_trial')}?floor=35")
    assert resp_locked.status_code == 200
    assert resp_locked.context["target_floor"] == 17


def test_arena_trial_team_limit_timeout_and_defender_troops_mechanics(manor_factory, monkeypatch) -> None:
    _seed_trial_templates()
    manor, _user = manor_factory(username="trial_mech_user")
    guests = _create_strong_manor_guests(manor, count=5, prefix="mech")
    cycle = get_or_create_active_trial_cycle()
    ArenaTrialProgress.objects.create(
        cycle=cycle,
        manor=manor,
        highest_cleared_floor=7,
        claimed_floors=list(range(1, 8)),
    )

    # F4 精锐3人限制：传 4 人应被拦截，传 3 人应通关
    with pytest.raises(ArenaGuestSelectionError, match="最多派遣 3 名门客"):
        challenge_arena_trial_floor(
            manor=manor,
            floor=4,
            team_guest_ids=[[guests[0].pk, guests[1].pk, guests[2].pk, guests[3].pk]],
        )
    attempt4 = challenge_arena_trial_floor(
        manor=manor,
        floor=4,
        team_guest_ids=[[guests[0].pk, guests[1].pk, guests[2].pk]],
    )
    assert attempt4.passed is True

    # F8 铁骑军阵：敌方包含嗜血铁骑且我方真实门客属性未被改动
    before_stats = [(g.force, g.intellect, g.defense_stat, g.agility, g.current_hp) for g in guests[:2]]
    attempt8 = challenge_arena_trial_floor(
        manor=manor,
        floor=8,
        team_guest_ids=[[guests[0].pk, guests[1].pk]],
    )
    assert attempt8.passed is True
    report8 = BattleReport.objects.get(pk=attempt8.primary_battle_report_id)
    assert "bloodthirsty_cavalry" in (report8.defender_troops or {})
    assert not (report8.attacker_troops or {})
    for g, expected in zip(guests[:2], before_stats):
        g.refresh_from_db()
        assert (g.force, g.intellect, g.defense_stat, g.agility, g.current_hp) == expected

    # F6 限时速杀（max_rounds=8）：若战胜敌军但总回合 > 8 应判定超时未通过且不解锁后续层
    report8.winner = "attacker"
    report8.rounds = [{"round": i + 1} for i in range(9)]
    report8.save(update_fields=["winner", "rounds"])

    monkeypatch.setattr("gameplay.services.arena.trial_core.execute_battle", lambda *args, **kwargs: report8)
    attempt6_timeout = challenge_arena_trial_floor(
        manor=manor,
        floor=6,
        team_guest_ids=[[guests[0].pk, guests[1].pk]],
    )
    assert attempt6_timeout.passed is False
    assert attempt6_timeout.reward_summary == {"timeout": True, "max_rounds": 8, "actual_rounds": 9}
    progress = ArenaTrialProgress.objects.get(cycle=cycle, manor=manor)
    assert progress.highest_cleared_floor == 8


def test_arena_trial_reward_display_and_grant_without_preseeded_item_templates(manor_factory) -> None:
    _seed_trial_templates()
    rules = load_arena_trial_rules()
    all_reward_keys: set[str] = set()
    for floor_cfg in rules["floors"]:
        all_reward_keys.update(((floor_cfg.get("first_clear_rewards") or {}).get("bound_items") or {}).keys())
    for tier in rules["ranking_rewards"]:
        all_reward_keys.update((tier.get("bound_items") or {}).keys())

    # 故意清理数据库中所有奖励道具模板，模拟未执行全量导入的运行库
    ItemTemplate.objects.filter(key__in=all_reward_keys).delete()
    cache.clear()

    manor, user = manor_factory(username="trial_no_item_tpl_user")
    guests = _create_strong_manor_guests(manor, count=3, prefix="notpl")

    client = Client()
    client.force_login(user)
    resp = client.get(reverse("gameplay:arena_trial"))
    assert resp.status_code == 200
    body = resp.content.decode("utf-8")

    for chinese_name in (
        "《驭雷术》秘术",
        "《破龙咒》秘术",
        "打工宝箱（小）",
        "《静水筹谋》秘术",
        "《铁壁心法》秘术",
        "《夺命连环剑》秘术",
        "打工宝箱（大）",
        "《天花乱坠》秘术",
        "《绝处逢生》秘术",
        "易筋经",
        "被动技能宝箱",
        "洗髓丹",
        "超级门客易容卡",
        "漆黑之剑（武）",
        "漆黑之剑（智）",
        "漆黑之剑（防）",
        "漆黑之剑（敏）",
    ):
        assert chinese_name in body
    for raw_key in (
        "book_thunder_control",
        "book_dragon_break_curse",
        "work_chest_small",
        "book_steadfast_planning",
        "book_iron_wall_heart",
        "green_to_blue_pill",
        "绿转蓝丸子",
        "book_fatal_chain_sword",
        "work_chest_large",
        "book_flower_rain",
        "book_last_chance_revival",
        "yijinjing",
        "passive_skill_book_box",
        "blue_to_purple_pill",
        "蓝转紫丸子",
        "guild_mechanism_blueprint_box",
        "super_guest_disguise_card",
        "dark_sword_force",
        "dark_sword_intellect",
        "dark_sword_defense",
        "dark_sword_agility",
    ):
        assert raw_key not in body

    # 通关第 3 层（非首领道具节点）与第 5 层（首领节点），应自动物化 ItemTemplate 并在信箱可正常领取
    cycle = get_or_create_active_trial_cycle()
    progress = ArenaTrialProgress.objects.create(
        cycle=cycle,
        manor=manor,
        highest_cleared_floor=2,
        claimed_floors=[1, 2],
    )
    attempt3 = challenge_arena_trial_floor(manor=manor, floor=3, team_guest_ids=[[guests[0].pk, guests[1].pk]])
    assert attempt3.passed is True
    assert attempt3.reward_summary["bound_items"] == {"experience_fruit": 5}
    msg3 = Message.objects.get(manor=manor, kind=Message.Kind.REWARD, title__contains="第 3 层首通奖励")
    assert "经验果×5" in msg3.body
    assert "experience_fruit" not in msg3.body

    progress.refresh_from_db()
    progress.highest_cleared_floor = 4
    progress.claimed_floors = [1, 2, 3, 4]
    progress.save(update_fields=["highest_cleared_floor", "claimed_floors"])

    attempt5 = challenge_arena_trial_floor(manor=manor, floor=5, team_guest_ids=[[guests[0].pk, guests[1].pk]])
    assert attempt5.passed is True
    assert attempt5.reward_summary["bound_items"] == {"experience_peach": 2, "recruitment_card": 2}
    msg5 = Message.objects.get(manor=manor, kind=Message.Kind.REWARD, title__contains="第 5 层首领首通里程碑")
    assert "经验桃子×2" in msg5.body
    assert "招募卡×2" in msg5.body

    claim_message_attachments(msg3)
    claim_message_attachments(msg5)
    assert InventoryItem.objects.filter(
        manor=manor, template__key="experience_fruit", bound_quantity=5, quantity=5
    ).exists()
    assert InventoryItem.objects.filter(
        manor=manor, template__key="experience_peach", bound_quantity=2, quantity=2
    ).exists()
    assert InventoryItem.objects.filter(
        manor=manor, template__key="recruitment_card", bound_quantity=2, quantity=2
    ).exists()


def test_arena_trial_theme_copy_and_attacker_bonus_mechanics(manor_factory) -> None:
    rules = load_arena_trial_rules()
    themes = {theme["key"]: theme for theme in rules["cycle"]["themes"]}
    assert set(themes.keys()) == {"iron_bastion", "gale_vanguard", "arcane_storm"}

    # 全表统一使用玩家看得懂的“文门客/武门客”和五维/气血，避免旧称谓与底层“攻击”术语
    raw_yaml = (DATA_DIR / "arena_trial.yaml").read_text(encoding="utf-8")
    assert "文官" not in raw_yaml
    assert "武将" not in raw_yaml
    assert "攻击" not in raw_yaml
    assert "attack:" not in raw_yaml

    # 页面展示描述只写我方属性加成，不写守军属性加成百分比
    import re

    pct_pattern = re.compile(r"[+\-]\d+%")
    for theme in rules["cycle"]["themes"]:
        summary = str(theme.get("summary") or "")
        assert "守军" not in summary, f"theme {theme['key']} summary must not mention defender bonuses: {summary}"
        if pct_pattern.search(summary):
            assert "我方" in summary
    for floor_cfg in rules["floors"]:
        floor_no = int(floor_cfg["floor"])
        for field_name in ("feature_tag", "mechanic_summary", "counter_tip"):
            text = str(floor_cfg.get(field_name) or "")
            for clause in re.split(r"[；;。！!]", text):
                if pct_pattern.search(clause):
                    assert "我方" in clause, f"F{floor_no} {field_name} non-player percent clause: {clause!r}"
                    before_player = clause.split("我方", 1)[0]
                    assert not pct_pattern.search(
                        before_player
                    ), f"F{floor_no} {field_name} must not describe defender stat bonus before 我方: {clause!r}"

    manor, _user = manor_factory(username="trial_bonus_user")
    civil_tpl, _ = GuestTemplate.objects.get_or_create(
        key="trial_bonus_civil",
        defaults={
            "name": "演武文门客",
            "archetype": "civil",
            "rarity": "orange",
            "base_attack": 120,
            "base_intellect": 260,
            "base_defense": 140,
            "base_agility": 150,
            "base_luck": 120,
            "base_hp": 3200,
        },
    )
    military_tpl, _ = GuestTemplate.objects.get_or_create(
        key="trial_bonus_military",
        defaults={
            "name": "演武武门客",
            "archetype": "military",
            "rarity": "orange",
            "base_attack": 260,
            "base_intellect": 100,
            "base_defense": 180,
            "base_agility": 160,
            "base_luck": 80,
            "base_hp": 4200,
        },
    )
    civil_guest = Guest.objects.create(
        manor=manor,
        template=civil_tpl,
        level=80,
        force=400,
        intellect=1000,
        defense_stat=500,
        agility=600,
        luck=120,
        current_hp=8000,
    )
    military_guest = Guest.objects.create(
        manor=manor,
        template=military_tpl,
        level=80,
        force=1000,
        intellect=300,
        defense_stat=600,
        agility=600,
        luck=80,
        current_hp=9000,
    )

    # 玄铁演武：文门客智力+15%、运势+18%，武门客生命+12%、防御+12%
    proxies_iron = build_full_hp_guest_snapshot_proxies([civil_guest, military_guest], include_guest_identity=True)
    orig_civil_attack = proxies_iron[0].attack
    orig_mil_hp = proxies_iron[1].max_hp
    orig_mil_def = proxies_iron[1].defense
    apply_trial_attacker_bonuses_to_proxies(
        proxies_iron, [civil_guest, military_guest], themes["iron_bastion"]["attacker_bonuses"]
    )
    assert proxies_iron[0].intellect == 1150
    assert proxies_iron[0].luck == 142
    assert proxies_iron[0].attack > orig_civil_attack
    assert proxies_iron[1].max_hp == int(round(orig_mil_hp * 1.12))
    assert proxies_iron[1].defense == int(round(orig_mil_def * 1.12))

    # 疾风演武：全员敏捷+16%、武力与智力+8%
    proxies_gale = build_full_hp_guest_snapshot_proxies([military_guest], include_guest_identity=True)
    orig_gale_attack = proxies_gale[0].attack
    orig_gale_def = proxies_gale[0].defense
    apply_trial_attacker_bonuses_to_proxies(proxies_gale, [military_guest], themes["gale_vanguard"]["attacker_bonuses"])
    assert proxies_gale[0].agility == 696
    assert proxies_gale[0].force == 1080
    assert proxies_gale[0].intellect == 324
    assert proxies_gale[0].defense == orig_gale_def
    assert proxies_gale[0].attack > orig_gale_attack

    # 守军合并属性倍率应受 MAX_MERGED_DEFENDER_ATTR_SCALE 钳制，防止极端叠乘失控
    _atk, clamped_def, _troops = merge_trial_combat_modifiers(
        {"defender_attr_scales": {"defense": 2.0}},
        {"defender_attr_scales": {"defense": 3.5}},
    )
    assert clamped_def["defense"] == MAX_MERGED_DEFENDER_ATTR_SCALE

    # 显式指定 attack 时不叠加 force/intellect 的属性攻增量，保持旧关卡倍率语义
    proxies_explicit = build_full_hp_guest_snapshot_proxies([military_guest], include_guest_identity=True)
    orig_explicit_attack = proxies_explicit[0].attack
    apply_trial_attacker_bonuses_to_proxies(
        proxies_explicit, [military_guest], {"military": {"attack": 1.1, "force": 1.2}}
    )
    assert proxies_explicit[0].force == 1200
    assert proxies_explicit[0].attack == int(round(orig_explicit_attack * 1.1))


def test_arena_trial_floors_31_35_dark_sword_rewards_and_migration_0294(manor_factory, monkeypatch) -> None:
    from importlib import import_module
    from types import SimpleNamespace

    from django.apps import apps
    from django.db import connection

    _seed_trial_templates()
    manor, _user = manor_factory(username="trial_f35_user")
    guests = _create_strong_manor_guests(manor, count=6, prefix="f35")
    cycle = get_or_create_active_trial_cycle()
    progress = ArenaTrialProgress.objects.create(
        cycle=cycle,
        manor=manor,
        highest_cleared_floor=30,
        claimed_floors=list(range(1, 31)),
    )

    now = timezone.now()
    dummy_report = BattleReport.objects.create(
        manor=manor,
        opponent_name="演武秘境模拟",
        battle_type="arena_trial",
        winner="attacker",
        rounds=[{"round": 1}, {"round": 2}],
        starts_at=now,
        completed_at=now,
    )
    monkeypatch.setattr("gameplay.services.arena.trial_core.execute_battle", lambda *args, **kwargs: dummy_report)

    # F31 首通发放漆黑之剑（武）
    attempt31 = challenge_arena_trial_floor(
        manor=manor,
        floor=31,
        team_guest_ids=[[guests[0].pk], [guests[1].pk], [guests[2].pk]],
    )
    assert attempt31.passed is True
    assert attempt31.reward_summary["bound_items"] == {"dark_sword_force": 1}
    msg31 = Message.objects.get(manor=manor, kind=Message.Kind.REWARD, title__contains="第 31 层首通奖励")
    assert "漆黑之剑（武）×1" in msg31.body

    # F35 终极首领首通发放玄境秘匣、洗髓丹、易筋经与春秋币（漆黑之剑收敛至 F31~F34 共 4 把）
    progress.refresh_from_db()
    progress.highest_cleared_floor = 34
    progress.claimed_floors = list(range(1, 35))
    progress.save(update_fields=["highest_cleared_floor", "claimed_floors"])

    attempt35 = challenge_arena_trial_floor(
        manor=manor,
        floor=35,
        team_guest_ids=[[guests[0].pk], [guests[1].pk], [guests[2].pk]],
    )
    assert attempt35.passed is True
    assert attempt35.reward_summary["bound_items"] == {
        "arena_trial_relic_chest": 1,
        "xisuidan": 1,
        "yijinjing": 2,
        "chunqiu_coin": 3,
    }
    msg35 = Message.objects.get(manor=manor, kind=Message.Kind.REWARD, title__contains="第 35 层首领首通里程碑")
    for label in ("演武玄境秘匣×1", "洗髓丹×1", "易筋经×2", "春秋币×3"):
        assert label in msg35.body
    claim_message_attachments(msg35)
    for key, expected_qty in (
        ("arena_trial_relic_chest", 1),
        ("xisuidan", 1),
        ("yijinjing", 2),
        ("chunqiu_coin", 3),
    ):
        assert InventoryItem.objects.filter(
            manor=manor, template__key=key, bound_quantity=expected_qty, quantity=expected_qty
        ).exists()

    # 迁移 0294 幂等同步旧活跃周期快照至 35 层
    migration = import_module("gameplay.migrations.0294_sync_arena_trial_35_floors")
    cycle.rules_snapshot = {"cycle": {"themes": []}, "floors": [{"floor": 1}]}
    cycle.save(update_fields=["rules_snapshot"])
    for _ in range(2):
        migration.sync_active_arena_trial_cycles(apps, SimpleNamespace(connection=connection))
        cycle.refresh_from_db()
        assert len(cycle.rules_snapshot["floors"]) == 35
        assert int(cycle.rules_snapshot["floors"][-1]["floor"]) == 35

    # 迁移 0295 幂等同步 F31~F35 强化难度并保留已结算历史周期快照
    migration_0295 = import_module("gameplay.migrations.0295_sync_arena_trial_f31_35_difficulty")
    legacy_settled = ArenaTrialCycle.objects.create(
        cycle_key="trial-20990101-settled",
        theme_key="iron_bastion",
        theme_name="玄铁演武",
        affix_summary="legacy",
        starts_at=now - timedelta(days=14),
        ends_at=now,
        status=ArenaTrialCycle.Status.SETTLED,
        rules_snapshot={"cycle": {"themes": []}, "floors": [{"floor": 35, "max_rounds": 15}]},
    )
    cycle.rules_snapshot = {"cycle": {"themes": []}, "floors": [{"floor": 35, "max_rounds": 20}]}
    cycle.save(update_fields=["rules_snapshot"])
    for _ in range(2):
        migration_0295.sync_active_arena_trial_f31_35_difficulty(apps, SimpleNamespace(connection=connection))
        cycle.refresh_from_db()
        legacy_settled.refresh_from_db()
        floors_by_no = {int(f["floor"]): f for f in cycle.rules_snapshot["floors"]}
        assert floors_by_no[4]["waves"][0]["stat_scale"] == 0.44
        assert floors_by_no[12]["max_rounds"] == 5
        assert floors_by_no[19]["max_rounds"] == 9
        assert floors_by_no[24]["max_rounds"] == 8
        assert floors_by_no[29]["max_rounds"] == 12
        assert floors_by_no[32]["max_rounds"] == 13
        assert floors_by_no[34]["max_rounds"] == 11
        assert floors_by_no[35]["max_rounds"] == 15
        assert floors_by_no[35]["waves"][2]["stat_scale"] == 0.77
        assert floors_by_no[35]["attacker_bonuses"] == {
            "all": {"force": 1.08, "intellect": 1.08, "defense": 1.08, "hp": 1.08}
        }
        assert all(not (w.get("attacker_bonuses") or {}) for w in floors_by_no[35]["waves"])
        assert legacy_settled.rules_snapshot["floors"][0]["max_rounds"] == 15


def test_arena_trial_challenge_consumes_action_points_and_rejects_insufficient(manor_factory, monkeypatch) -> None:
    _seed_trial_templates()
    manor, user = manor_factory(username="trial_ap_user")
    guests = _create_strong_manor_guests(manor, count=3, prefix="ap")
    now = timezone.now()
    manor.action_points = 25
    manor.action_points_updated_at = now
    manor.save(update_fields=["action_points", "action_points_updated_at"])

    # 非法跳层不消耗行动力
    with pytest.raises(ArenaGuestSelectionError):
        challenge_arena_trial_floor(manor=manor, floor=3, team_guest_ids=[[guests[0].pk]], now=now)
    manor.refresh_from_db()
    assert manor.action_points == 25

    win_report = BattleReport.objects.create(
        manor=manor,
        opponent_name="演武秘境模拟-胜",
        battle_type="arena_trial",
        winner="attacker",
        rounds=[{"round": 1}],
        starts_at=now,
        completed_at=now,
    )
    lose_report = BattleReport.objects.create(
        manor=manor,
        opponent_name="演武秘境模拟-负",
        battle_type="arena_trial",
        winner="defender",
        rounds=[{"round": 1}],
        starts_at=now,
        completed_at=now,
    )

    # 通关扣除 10 点行动力：25 -> 15
    monkeypatch.setattr("gameplay.services.arena.trial_core.execute_battle", lambda *args, **kwargs: win_report)
    attempt1 = challenge_arena_trial_floor(manor=manor, floor=1, team_guest_ids=[[guests[0].pk]], now=now)
    assert attempt1.passed is True
    manor.refresh_from_db()
    assert manor.action_points == 15

    # 挑战失败同样扣除 10 点行动力：15 -> 5
    monkeypatch.setattr("gameplay.services.arena.trial_core.execute_battle", lambda *args, **kwargs: lose_report)
    attempt2 = challenge_arena_trial_floor(manor=manor, floor=2, team_guest_ids=[[guests[0].pk]], now=now)
    assert attempt2.passed is False
    manor.refresh_from_db()
    assert manor.action_points == 5

    # 剩余 5 点不足 10 点，拒绝开战且不新增挑战记录
    before_attempts = ArenaTrialAttempt.objects.filter(manor=manor).count()
    with pytest.raises(ActionPointsInsufficientError, match="行动力不足"):
        challenge_arena_trial_floor(manor=manor, floor=2, team_guest_ids=[[guests[0].pk]], now=now)
    manor.refresh_from_db()
    assert manor.action_points == 5
    assert ArenaTrialAttempt.objects.filter(manor=manor).count() == before_attempts

    # 页面展示行动力消耗提示，且 POST 在行动力不足时友好提示
    client = Client()
    client.force_login(user)
    resp_get = client.get(reverse("gameplay:arena_trial"))
    assert resp_get.status_code == 200
    body = resp_get.content.decode("utf-8")
    assert "每次挑战消耗 10 行动力" in body
    assert "-10行动力" in body

    resp_post = client.post(
        reverse("gameplay:arena_trial_challenge"),
        {"floor": "2", "team_1_guests": [str(guests[0].pk)]},
        follow=True,
    )
    assert resp_post.status_code == 200
    assert "行动力不足" in resp_post.content.decode("utf-8")


def test_arena_trial_sweep_from_previous_cycle_and_high_floor_ranking_rounds(manor_factory, monkeypatch) -> None:
    from gameplay.selectors.arena.trial import get_arena_trial_page_context

    _seed_trial_templates()
    manor, user = manor_factory(username="trial_sweep_user")
    guests = _create_strong_manor_guests(manor, count=6, prefix="swp")
    now = timezone.now()
    manor.action_points = 500
    manor.action_points_updated_at = now
    manor.save(update_fields=["action_points", "action_points_updated_at"])

    current_cycle = get_or_create_active_trial_cycle(now=now)
    prev_cycle = ArenaTrialCycle.objects.create(
        cycle_key="trial-prev-sweep",
        theme_key="iron_bastion",
        theme_name="玄铁演武",
        affix_summary="prev",
        starts_at=current_cycle.starts_at - timedelta(days=14),
        ends_at=current_cycle.starts_at,
        status=ArenaTrialCycle.Status.SETTLED,
        rules_snapshot=current_cycle.rules_snapshot,
    )
    # 历史周期通关 32 层 -> 本期可一键扫荡至 min(25, 32-5) = 第 25 层（每层 5 行动力 = 125）
    ArenaTrialProgress.objects.create(
        cycle=prev_cycle,
        manor=manor,
        highest_cleared_floor=32,
        total_clear_rounds=30,
        best_cleared_at=current_cycle.starts_at - timedelta(days=1),
    )

    page_ctx = get_arena_trial_page_context(manor, now=now)
    assert page_ctx["sweep_plan"]["can_sweep"] is True
    assert page_ctx["sweep_plan"]["from_floor"] == 1
    assert page_ctx["sweep_plan"]["to_floor"] == 25
    assert page_ctx["sweep_plan"]["ap_cost"] == 125

    client = Client()
    client.force_login(user)
    resp_get = client.get(reverse("gameplay:arena_trial"))
    body = resp_get.content.decode("utf-8")
    assert "at-theme-strip" in body
    assert current_cycle.theme_name in body
    assert "一键扫荡 F1~F25（-125行动力）" in body

    # 通过 POST 视图一键扫荡 F1~F25
    initial_coins = int(manor.arena_coins)
    initial_silver = int(manor.silver)
    resp_sweep = client.post(reverse("gameplay:arena_trial_sweep"), follow=True)
    assert resp_sweep.status_code == 200
    assert "一键扫荡" in resp_sweep.content.decode("utf-8")

    manor.refresh_from_db()
    progress = ArenaTrialProgress.objects.get(cycle=current_cycle, manor=manor)
    assert progress.highest_cleared_floor == 25
    assert progress.claimed_floors == list(range(1, 26))
    assert progress.total_clear_rounds == 0  # F1~F25 不计入核心竞速回合（F26+）
    assert manor.action_points == 375
    assert int(manor.arena_coins) > initial_coins
    # 大额扫荡银两随合并邮件附件发放，避免直入银库爆仓丢失
    assert int(manor.silver) == initial_silver
    sweep_msgs = list(Message.objects.filter(manor=manor, kind=Message.Kind.REWARD, title__contains="第 1~25 层扫荡"))
    assert len(sweep_msgs) == 1
    assert sweep_msgs[0].attachments.get("bound_items")
    assert int((sweep_msgs[0].attachments.get("resources") or {}).get("silver") or 0) > 0
    assert "见附件" in sweep_msgs[0].body
    claim_message_attachments(sweep_msgs[0])
    manor.refresh_from_db()
    assert int(manor.silver) > initial_silver

    # 校验器与规则加载层应拦截 sweep_max_floor >= ranking_rounds_min_floor，防止 0 回合空降榜首
    from core.utils.yaml_validators.activities import validate_arena_trial
    from gameplay.services.arena.trial_rules import get_trial_sweep_config

    bad_doc = {
        "cycle": {
            "anchor_date": "2026-11-12",
            "duration_days": 14,
            "max_guests_per_team": 5,
            "ranking_min_floor": 30,
            "ranking_rounds_min_floor": 26,
            "sweep_max_floor": 26,
            "themes": [{"key": "iron_bastion", "name": "玄铁演武"}],
        },
        "ranking_rewards": [],
        "floors": [
            {
                "floor": 1,
                "title": "F1",
                "required_teams": 1,
                "waves": [{"name": "W1", "enemy_level": 1, "guests": [{"key": "k"}]}],
            }
        ],
    }
    bad_result = validate_arena_trial(bad_doc)
    assert any("sweep_max_floor" in err.path for err in bad_result.errors)
    clamped_max, _, _ = get_trial_sweep_config(rules={"cycle": {"ranking_rounds_min_floor": 26, "sweep_max_floor": 30}})
    assert clamped_max == 25

    # 再次扫荡应拒绝
    with pytest.raises(ArenaGuestSelectionError, match="没有可一键扫荡"):
        sweep_arena_trial_floors(manor=manor, now=now, cycle=current_cycle)

    # 通关 F26 计入核心竞速回合，重打 F1 刷新单层记录但不污染 total_clear_rounds
    report_2r = BattleReport.objects.create(
        manor=manor,
        opponent_name="演武模拟",
        battle_type="arena_trial",
        winner="attacker",
        rounds=[{"round": 1}, {"round": 2}],
        starts_at=now,
        completed_at=now,
    )
    monkeypatch.setattr("gameplay.services.arena.trial_core.execute_battle", lambda *args, **kwargs: report_2r)
    attempt26 = challenge_arena_trial_floor(
        manor=manor,
        floor=26,
        team_guest_ids=[[guests[0].pk], [guests[1].pk], [guests[2].pk]],
        now=now,
        cycle=current_cycle,
    )
    assert attempt26.passed is True
    assert attempt26.total_rounds == 6  # 3 阵 × 2 回合
    progress.refresh_from_db()
    assert progress.highest_cleared_floor == 26
    assert progress.total_clear_rounds == 6

    attempt1_reclear = challenge_arena_trial_floor(
        manor=manor,
        floor=1,
        team_guest_ids=[[guests[0].pk]],
        now=now,
        cycle=current_cycle,
    )
    assert attempt1_reclear.passed is True
    progress.refresh_from_db()
    assert progress.floor_best_rounds["1"] == 2
    assert progress.total_clear_rounds == 6  # 仍只统计 F26+


def test_arena_trial_expired_cycle_guard_rank50_and_null_timestamp_order(manor_factory) -> None:
    from gameplay.selectors.arena.trial import get_arena_trial_page_context

    _seed_trial_templates()
    now = timezone.now()
    cycle = get_or_create_active_trial_cycle(now=now)

    # 构造 52 名上榜玩家：排行榜应展示前 50 名，第 51 名在 my_ranking_summary 准确看到名次 51
    manors = []
    for idx in range(52):
        m, _u = manor_factory(username=f"trial_rank50_u{idx:02d}")
        manors.append(m)
        ArenaTrialProgress.objects.create(
            cycle=cycle,
            manor=m,
            highest_cleared_floor=30,
            total_clear_rounds=30 + idx,
            best_cleared_at=now - timedelta(minutes=100 - idx),
        )

    ctx_51 = get_arena_trial_page_context(manors[50], now=now)
    assert len(ctx_51["leaderboard_rows"]) == 50
    assert ctx_51["leaderboard_rows"][24]["rank"] == 25  # 突破旧 20 名截断
    assert ctx_51["my_ranking_summary"]["rank"] == 51
    assert ctx_51["my_ranking_summary"]["in_reward_zone"] is False

    ctx_25 = get_arena_trial_page_context(manors[24], now=now)
    assert ctx_25["my_ranking_summary"]["rank"] == 25
    assert ctx_25["my_ranking_summary"]["in_reward_zone"] is True

    # 验证 F31（田忌赛马）与 F35（四象终试）的波次压力优先级与文武推荐准确对应战术定位
    ArenaTrialProgress.objects.filter(cycle=cycle, manor=manors[0]).update(highest_cleared_floor=35)
    ctx_f31 = get_arena_trial_page_context(manors[0], selected_floor=31, now=now)
    assert [row["priority_order"] for row in ctx_f31["team_slot_rows"]] == [3, 1, 2]
    assert [row["preferred_archetype"] for row in ctx_f31["team_slot_rows"]] == ["any", "military", "civil"]
    ctx_f35 = get_arena_trial_page_context(manors[0], selected_floor=35, now=now)
    assert [row["priority_order"] for row in ctx_f35["team_slot_rows"]] == [2, 3, 1]
    assert [row["preferred_archetype"] for row in ctx_f35["team_slot_rows"]] == ["military", "civil", "any"]
    ArenaTrialProgress.objects.filter(cycle=cycle, manor=manors[0]).update(highest_cleared_floor=30)

    # 过期但尚未结算的周期应拒绝挑战与扫荡，防止跨零点 5 分钟窗口继续刷榜
    guest = _create_strong_manor_guests(manors[0], count=1, prefix="exp")[0]
    cycle.ends_at = now - timedelta(seconds=1)
    cycle.save(update_fields=["ends_at"])
    with pytest.raises(ArenaGuestSelectionError, match="周期已结算"):
        challenge_arena_trial_floor(manor=manors[0], floor=1, team_guest_ids=[[guest.pk]], now=now, cycle=cycle)
    with pytest.raises(ArenaGuestSelectionError, match="周期已结算"):
        sweep_arena_trial_floors(manor=manors[0], now=now, cycle=cycle)

    # 结算排序：同层同回合时，best_cleared_at=None 应排在有时间记录玩家之后
    m_with_ts, _ = manor_factory(username="trial_tie_ts")
    m_null_ts, _ = manor_factory(username="trial_tie_null")
    ArenaTrialProgress.objects.create(
        cycle=cycle, manor=m_null_ts, highest_cleared_floor=35, total_clear_rounds=40, best_cleared_at=None
    )
    ArenaTrialProgress.objects.create(
        cycle=cycle, manor=m_with_ts, highest_cleared_floor=35, total_clear_rounds=40, best_cleared_at=now
    )
    assert settle_due_arena_trial_cycles(now=now) == 1
    p_ts = ArenaTrialProgress.objects.get(cycle=cycle, manor=m_with_ts)
    p_null = ArenaTrialProgress.objects.get(cycle=cycle, manor=m_null_ts)
    assert p_ts.final_rank == 1
    assert p_null.final_rank == 2


def test_arena_trial_migration_0403_syncs_active_cycle_and_recomputes_rounds(manor_factory) -> None:
    from importlib import import_module
    from types import SimpleNamespace

    from django.apps import apps
    from django.db import connection

    _seed_trial_templates()
    now = timezone.now()
    manor, _ = manor_factory(username="trial_mig0403_user")
    active_cycle = get_or_create_active_trial_cycle(now=now)
    active_cycle.rules_snapshot = {"cycle": {"themes": []}, "floors": [{"floor": 1}]}
    active_cycle.save(update_fields=["rules_snapshot"])

    settled_cycle = ArenaTrialCycle.objects.create(
        cycle_key="trial-20990115-settled",
        theme_key="iron_bastion",
        theme_name="旧玄铁演武",
        affix_summary="legacy",
        starts_at=now - timedelta(days=28),
        ends_at=now - timedelta(days=14),
        status=ArenaTrialCycle.Status.SETTLED,
        rules_snapshot={"cycle": {"themes": []}, "floors": [{"floor": 1}]},
    )
    active_progress = ArenaTrialProgress.objects.create(
        cycle=active_cycle,
        manor=manor,
        highest_cleared_floor=30,
        floor_best_rounds={"1": 2, "25": 5, "26": 8, "30": 11},
        total_clear_rounds=26,  # 旧全层汇总口径
    )
    settled_progress = ArenaTrialProgress.objects.create(
        cycle=settled_cycle,
        manor=manor,
        highest_cleared_floor=30,
        floor_best_rounds={"1": 2, "26": 8},
        total_clear_rounds=10,
    )

    mig = import_module("gameplay.migrations.0403_optimize_arena_trial_rules_and_rewards")
    for _ in range(2):
        mig.sync_active_arena_trial_optimization(apps, SimpleNamespace(connection=connection))
        active_cycle.refresh_from_db()
        settled_cycle.refresh_from_db()
        active_progress.refresh_from_db()
        settled_progress.refresh_from_db()
        assert len(active_cycle.rules_snapshot["floors"]) == 35
        assert active_cycle.rules_snapshot["cycle"]["ranking_rounds_min_floor"] == 26
        assert (
            active_progress.total_clear_rounds
            == compute_trial_ranking_rounds(active_progress.floor_best_rounds, rules=active_cycle.rules_snapshot)
            == 19
        )
        # 已结算历史周期不被改动
        assert settled_cycle.theme_name == "旧玄铁演武"
        assert settled_progress.total_clear_rounds == 10
