"""同等级、同档装备的三人对战。运行 python -m scripts.analysis.qiannv_balance。"""

import random
from collections import Counter
from contextlib import nullcontext
from copy import deepcopy
from unittest.mock import patch

from scripts.analysis.rate_mission_difficulty import GEAR_TIERS, bootstrap

STORY = (
    ("orig_ning_caichen", "qn_haoran"),
    ("orig_nie_xiaoqian", "qn_bailing"),
    ("orig_yan_chixia", "qn_qiankun"),
)
REFERENCE = (
    ("orig_niulang", "niulang_star_magpie"),
    ("orig_zhinv", "zhinv_cloud_brocade"),
    ("orig_edward_purple", "dragon_roar"),
)


def team(roster, side, seed, tiandi):
    from battle.combatants_pkg import build_guest_combatants, build_named_ai_guests

    entries = [
        {"key": key, "skills": [active, "qn_tiandi" if key in tiandi else "iron_wall_heart"]} for key, active in roster
    ]
    guests = build_named_ai_guests(entries, level=100, rng=random.Random(seed))
    for guest in guests:
        gear = GEAR_TIERS["purple_grad"][guest.archetype]
        guest.force += gear.force
        guest.intellect += gear.intellect
        guest.defense_stat += gear.defense
        guest.agility += gear.agility
        guest.luck += gear.luck
        guest.hp_bonus = gear.hp
        guest.current_hp = guest.max_hp
    return build_guest_combatants(guests, side, limit=len(guests))


def measure(reference_roster, trials):
    from battle.combatants_pkg import assign_agility_based_priorities
    from battle.constants import get_battle_config
    from battle.random_context import RNG_STREAM_COMBAT, BattleRandomContext
    from battle.simulation import qiannv, simulate_battle

    modes = {"铁壁": set(), "仅燕": {qiannv.YAN}, "全员": {k for k, _ in STORY}}
    totals = {name: Counter() for name in [*modes, "全员关闭挡刀"]}
    for seed in range(510000, 510000 + trials):
        for side, other in [("attacker", "defender"), ("defender", "attacker")]:
            reference = team(reference_roster, other, seed, set())
            for mode, learned in modes.items():
                story = team(STORY, side, seed, learned)
                for disable in [False, True] if mode == "全员" else [False]:
                    stats = totals["全员关闭挡刀" if disable else mode]
                    allies, enemies = deepcopy(story), deepcopy(reference)
                    a, d = (allies, enemies) if side == "attacker" else (enemies, allies)
                    assign_agility_based_priorities(a, d)
                    guard = (
                        patch.object(qiannv, "redirect_target", lambda target, *_: target) if disable else nullcontext()
                    )
                    with guard:
                        result = simulate_battle(
                            a,
                            d,
                            rng=BattleRandomContext.create(seed).rng(RNG_STREAM_COMBAT),
                            seed=seed,
                            travel_seconds=0,
                            config=get_battle_config("task1"),
                        )
                    stats["胜" if result.winner == side else "负" if result.winner == other else "平"] += 1
                    for unit in allies:
                        stats[unit.name + "存活"] += int(unit.hp > 0)
                    for row in result.rounds:
                        for event in row["events"]:
                            for segment in [event, *event.get("additional_attacks", [])]:
                                for hit in [segment, *segment.get("additional_targets", [])]:
                                    stats["挡刀段数"] += sum(
                                        passive.get("effect") == "天地无极"
                                        for passive in hit.get("passive_events_before", [])
                                    )
                            stats["束缚跳过"] += int(event.get("status") == "bound")
                            stats.update(event.get("skills") or [])
    for mode, stats in totals.items():
        print(mode, dict(stats))


def main(trials=400):
    bootstrap([key for key, _ in STORY + REFERENCE])
    from battle.combatants_pkg.cache import get_guest_templates_by_keys

    key = "orig_yan_chixia"
    yan = get_guest_templates_by_keys([key])[key]

    # 只修改隔离分析进程内的模板副本，比较两种成长配比。
    def adjusted(keys):
        templates = get_guest_templates_by_keys(keys)
        if key in templates:
            templates[key].attribute_weights = dict(yan.attribute_weights, intellect=20, defense=20)
        return templates

    for active in ("dragon_roar", "prison_break_blade"):
        opponent = (*REFERENCE[:2], ("orig_edward_purple", active))
        print(active, "原成长", flush=True)
        measure(opponent, trials)
        with patch("battle.combatants_pkg.ai_generator.get_guest_templates_by_keys", adjusted):
            print(active, "防御20", flush=True)
            measure(opponent, trials)


if __name__ == "__main__":
    main()
