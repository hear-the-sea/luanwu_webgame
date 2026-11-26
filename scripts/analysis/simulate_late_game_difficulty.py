#!/usr/bin/env python3
"""在隔离内存数据库中用正式战斗引擎仿真评估演武秘境（35层）与帮会周常多阶段首领（3 Boss × 3 阶段）。"""

from __future__ import annotations

import argparse
import json
import random
import sys
from functools import lru_cache
from pathlib import Path
from statistics import mean
from typing import Any
from unittest.mock import patch

import yaml

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

# 6 档标准 5 门客小队梯度（对齐 scripts/analysis/rate_mission_difficulty.py）
TEAM_PROFILES: dict[str, tuple[int, int, str, int, int, str]] = {
    "T1": (5, 35, "blue", 20, 4, "新手·5蓝Lv35"),
    "T2": (5, 50, "purple", 35, 5, "中期·5紫Lv50"),
    "T3": (5, 70, "purple", 55, 7, "中后期·5紫Lv70"),
    "T4": (5, 85, "orange", 70, 8, "后期主力·5橙Lv85"),
    "T5": (5, 100, "orange", 90, 10, "毕业·5橙Lv100"),
    "T6": (5, 100, "orange", 135, 10, "顶配·5橙Lv100高装"),
}

# 演武秘境多队接力玩家档位（队1主力 / 队2次主力 / 队3替补）
PLAYER_TIERS: list[tuple[str, str, list[str]]] = [
    ("P1", "新手(T1)", ["T1", "T1", "T1"]),
    ("P2", "中期(T2+T1)", ["T2", "T1", "T1"]),
    ("P3", "中后期(T3+T2+T1)", ["T3", "T2", "T1"]),
    ("P4", "后期(T4+T3+T2)", ["T4", "T3", "T2"]),
    ("P5", "毕业(T5+T4+T3)", ["T5", "T4", "T3"]),
    ("P6", "顶配(T6+T5+T4)", ["T6", "T5", "T4"]),
]


def _read_yaml(relative: str) -> Any:
    return yaml.safe_load((ROOT / relative).read_text(encoding="utf-8"))


def bootstrap_memory_db() -> tuple[dict[str, Any], dict[str, Any]]:
    import django
    from django.conf import settings

    if not settings.configured:
        settings.configure(
            BASE_DIR=ROOT,
            USE_TZ=True,
            TIME_ZONE="Asia/Shanghai",
            SECRET_KEY="isolated-late-game-simulation",
            INSTALLED_APPS=[
                "django.contrib.auth",
                "django.contrib.contenttypes",
                "django.contrib.sessions",
                "accounts",
                "gameplay",
                "guests",
                "battle",
                "trade",
                "guilds",
            ],
            AUTH_USER_MODEL="accounts.User",
            DATABASES={"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}},
            CACHES={"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}},
            MEDIA_URL="/media/",
            STATIC_URL="/static/",
            DEFAULT_AUTO_FIELD="django.db.models.BigAutoField",
        )
        django.setup()

    from django.db import connection

    from battle.combatants_pkg import clear_guest_template_cache
    from battle.models import TroopTemplate
    from guests.management.commands.load_guest_templates import Command
    from guests.models import GuestTemplate, Skill

    assert connection.vendor == "sqlite" and connection.settings_dict["NAME"] == ":memory:"
    existing_tables = set(connection.introspection.table_names())
    with connection.schema_editor() as editor:
        for model in (Skill, GuestTemplate, TroopTemplate):
            if model._meta.db_table not in existing_tables:
                editor.create_model(model)

    trial_doc = _read_yaml("data/arena_trial.yaml")
    boss_doc = _read_yaml("data/guild_weekly_boss.yaml")

    Skill.objects.all().delete()
    sfields = {f.name for f in Skill._meta.fields}
    for row in _read_yaml("data/guest_skills.yaml")["skills"]:
        Skill.objects.create(**{k: v for k, v in row.items() if k in sfields})

    required_guests = {g["key"] for fl in trial_doc["floors"] for w in fl["waves"] for g in w["guests"]}
    required_guests |= {g["key"] for b in boss_doc["bosses"] for st in b["stages"] for g in st["guests"]}

    profiles = _read_yaml("data/guest_templates.yaml")["attribute_profiles"]
    cmd = Command()
    loaded: set[str] = set()
    for path in sorted((ROOT / "data/guests").glob("*.yaml")):
        for rarity, entries in (yaml.safe_load(path.read_text(encoding="utf-8")) or {}).get("heroes", {}).items():
            for entry in entries:
                if entry["key"] not in required_guests:
                    continue
                arch = entry.get("archetype", "military")
                built = cmd._build_template_from_stats(
                    entry,
                    rarity,
                    arch,
                    entry.get("custom_stats") or profiles[rarity][arch],
                )
                skills = built.pop("skills")
                built.pop("avatar", None)
                tpl, _ = GuestTemplate.objects.update_or_create(key=built.pop("key"), defaults=built)
                tpl.initial_skills.set(Skill.objects.filter(key__in=skills))
                loaded.add(tpl.key)
    missing = required_guests - loaded
    if missing:
        raise AssertionError(f"missing guest templates referenced in YAML: {sorted(missing)}")

    for rarity in ("blue", "purple", "orange"):
        for arch in ("military", "civil"):
            built = cmd._build_template_from_stats(
                {"key": f"sim_ref_{rarity}_{arch}", "name": f"基准{rarity}{arch}"},
                rarity,
                arch,
                profiles[rarity][arch],
            )
            built.pop("skills")
            built.pop("avatar", None)
            GuestTemplate.objects.update_or_create(key=built.pop("key"), defaults=built)
    clear_guest_template_cache()

    TroopTemplate.objects.all().delete()
    tfields = {f.name for f in TroopTemplate._meta.fields}
    for row in _read_yaml("data/troop_templates.yaml")["troops"]:
        TroopTemplate.objects.create(**{k: v for k, v in row.items() if k in tfields})

    return trial_doc, boss_doc


@lru_cache(maxsize=4096)
def _build_team_blueprint(spec_name: str, seed: int, with_troops: bool) -> tuple[list[Any], dict[str, int]]:
    from battle.combatants_pkg import build_guest_combatants, build_named_ai_guests, build_troop_combatants
    from core.game_data.technology import build_uniform_tech_levels
    from guests.models import Skill
    from guests.services.skills import collect_unmet_skill_requirements

    cnt, lv, rar, eq, tech, _label = TEAM_PROFILES[spec_name]
    archs = ["civil" if i % 3 == 2 else "military" for i in range(cnt)]
    with patch(
        "battle.combatants_pkg.ai_generator.allocate_ai_attribute_points",
        side_effect=lambda guest, total_points, *, rng: {
            "intellect" if guest.archetype == "civil" else "force": total_points
        },
    ):
        guests = build_named_ai_guests(
            [f"sim_ref_{rar}_{a}" for a in archs],
            level=lv,
            rng=random.Random(seed + 900000),
        )

    for g in guests:
        naked = dict(force=g.force, intellect=g.intellect, defense=g.defense_stat, agility=g.agility)
        atks = (
            (
                "city_felling_strike",
                "prison_break_blade",
                "meteor_pierce_moon",
                "fatal_chain_sword",
                "thunder_control",
                "ice_curse",
            )
            if g.archetype == "military"
            else ("brahma_true_fire", "five_thunder_descent", "thunder_nine_heavens", "flower_rain", "ice_curse")
        )
        learned: list[str] = []
        for k in atks:
            if not collect_unmet_skill_requirements(g, Skill.objects.get(key=k), non_equipment_attributes=naked):
                learned.append(k)
                break
        for k in ("iron_wall_heart", "steadfast_planning"):
            if not collect_unmet_skill_requirements(g, Skill.objects.get(key=k), non_equipment_attributes=naked):
                learned.append(k)
        setattr(g, "_override_skills", learned)
        g.force += eq
        g.intellect += eq
        g.defense_stat += eq
        g.agility += eq
        g.current_hp = g.max_hp

    units = build_guest_combatants(guests, "attacker", limit=cnt)
    loadout: dict[str, int] = {}
    if with_troops:
        cap = sum(g.troop_capacity for g in guests)
        tkeys = (
            ("dao_sheng", "qiang_wang", "jian_sheng", "quan_sheng", "arrow_god")
            if rar == "orange"
            else ("dao_jie", "qiang_hao", "jian_hao", "quan_ba", "divine_archer")
        )
        per = cap // len(tkeys)
        loadout = {k: per for k in tkeys if per > 0}
        units += build_troop_combatants(loadout, "attacker", tech_levels=build_uniform_tech_levels(tech))
    return units, loadout


def _clone_units(spec_name: str, seed: int, with_troops: bool) -> tuple[list[Any], dict[str, int]]:
    import copy

    units, loadout = _build_team_blueprint(spec_name, seed, with_troops)
    return copy.deepcopy(units), dict(loadout)


def _scale_sim_attacker_units(units: list[Any], attacker_bonuses: dict[str, dict[str, float]]) -> None:
    if not attacker_bonuses:
        return
    from types import SimpleNamespace

    from guests.guest_rules import compute_guest_attack_attribute_component

    all_scope = attacker_bonuses.get("all") or {}
    for unit in units:
        archetype = "civil" if "_civil" in str(getattr(unit, "template_key", "")) else "military"
        arch_scope = attacker_bonuses.get(archetype) or {}
        if not all_scope and not arch_scope:
            continue
        combined: dict[str, float] = dict(all_scope)
        for stat_key, mult in arch_scope.items():
            combined[stat_key] = combined.get(stat_key, 1.0) * float(mult)

        orig_attr_attack = compute_guest_attack_attribute_component(
            SimpleNamespace(force=unit.force_attr, intellect=unit.intellect_attr, archetype=archetype)
        )
        explicit_attack_scaled = False
        attr_attack_changed = False

        for stat_key, mult in combined.items():
            if mult == 1.0:
                continue
            if stat_key == "hp":
                new_max = max(1, min(999999, int(round(int(unit.max_hp) * mult))))
                unit.max_hp = new_max
                unit.hp = new_max
                unit.initial_hp = new_max
            elif stat_key == "attack":
                unit.attack = min(999999.0, float(unit.attack) * mult)
                explicit_attack_scaled = True
            elif stat_key == "defense":
                unit.defense = min(999999.0, float(unit.defense) * mult)
                unit.defense_attr = max(1, min(999999, int(round(int(unit.defense_attr) * mult))))
            elif stat_key == "force":
                unit.force_attr = max(1, min(999999, int(round(int(unit.force_attr) * mult))))
                attr_attack_changed = True
            elif stat_key == "intellect":
                unit.intellect_attr = max(1, min(999999, int(round(int(unit.intellect_attr) * mult))))
                attr_attack_changed = True
            elif stat_key == "agility":
                unit.agility = max(1, min(999999, int(round(int(unit.agility) * mult))))
            elif stat_key == "luck":
                unit.luck = max(1, min(999999, int(round(int(unit.luck) * mult))))

        if attr_attack_changed and not explicit_attack_scaled:
            new_attr_attack = compute_guest_attack_attribute_component(
                SimpleNamespace(force=unit.force_attr, intellect=unit.intellect_attr, archetype=archetype)
            )
            unit.attack = max(1.0, min(999999.0, float(unit.attack) + (new_attr_attack - orig_attr_attack)))


def simulate_arena_trial(
    trial_doc: dict[str, Any],
    *,
    seeds: int,
    seed_start: int,
    theme_key: str = "iron_bastion",
) -> list[dict[str, Any]]:
    from battle.combatants_pkg import (
        assign_agility_based_priorities,
        build_guest_combatants,
        build_scaled_ai_guests,
        build_troop_combatants,
    )
    from battle.constants import get_battle_config
    from battle.simulation import simulate_battle
    from gameplay.services.arena.trial_rules import merge_trial_combat_modifiers

    cfg = get_battle_config("arena_trial")
    theme_cfg: dict[str, Any] = next(
        (t for t in (trial_doc.get("cycle") or {}).get("themes", []) if t.get("key") == theme_key),
        {},
    )
    rows: list[dict[str, Any]] = []
    for floor_cfg in trial_doc["floors"]:
        fno = int(floor_cfg["floor"])
        max_guests = int(floor_cfg.get("max_guests_per_team") or 5)
        max_rounds = int(floor_cfg.get("max_rounds") or 0)
        tier_stats: dict[str, dict[str, float]] = {}
        for tier_id, _tier_label, team_specs in PLAYER_TIERS:
            wins = 0
            rounds_on_win: list[int] = []
            for s in range(seeds):
                seed = seed_start + fno * 100 + s
                passed = True
                total_r = 0
                for widx, wave in enumerate(floor_cfg["waves"]):
                    atk, _ = _clone_units(team_specs[widx], seed + widx * 17, False)
                    atk = atk[:max_guests]
                    atk_bonuses, def_scales, def_troops = merge_trial_combat_modifiers(theme_cfg, floor_cfg, wave)
                    _scale_sim_attacker_units(atk, atk_bonuses)
                    defs = build_scaled_ai_guests(
                        wave["guests"],
                        level=int(wave["enemy_level"]),
                        stat_scale=float(wave.get("stat_scale") or 1.0),
                        hp_scale=float(wave.get("hp_scale") or 1.0),
                        attr_scales=def_scales or None,
                        rng=random.Random(seed + 30000 + widx),
                    )
                    def_units = build_guest_combatants(defs, "defender", limit=len(defs))
                    if def_troops:
                        def_units += build_troop_combatants(def_troops, "defender")
                    assign_agility_based_priorities(atk, def_units)
                    sim = simulate_battle(
                        atk,
                        def_units,
                        rng=random.Random(seed + 60000 + widx),
                        seed=seed + widx,
                        travel_seconds=0,
                        config=cfg,
                    )
                    total_r += len(sim.rounds)
                    if sim.winner != "attacker":
                        passed = False
                        break
                if passed and max_rounds > 0 and total_r > max_rounds:
                    passed = False
                if passed:
                    wins += 1
                    rounds_on_win.append(total_r)
            tier_stats[tier_id] = {
                "win_rate": round(wins * 100.0 / seeds, 1),
                "avg_rounds": round(mean(rounds_on_win), 1) if rounds_on_win else 0.0,
            }
        rows.append(
            {
                "floor": fno,
                "title": str(floor_cfg["title"]),
                "feature_tag": str(floor_cfg.get("feature_tag") or ""),
                "required_teams": int(floor_cfg["required_teams"]),
                "is_boss_floor": bool(floor_cfg.get("is_boss_floor")),
                "tiers": tier_stats,
            }
        )
    return rows


def simulate_guild_boss(boss_doc: dict[str, Any], *, seeds: int, seed_start: int) -> list[dict[str, Any]]:
    from battle.combatants_pkg import (
        assign_agility_based_priorities,
        build_guest_combatants,
        build_scaled_ai_guests,
        build_troop_combatants,
    )
    from battle.constants import get_battle_config
    from battle.report_events import iter_damage_events
    from battle.simulation import simulate_battle
    from core.game_data.technology import get_guest_stat_bonuses, resolve_enemy_tech_levels

    cfg = get_battle_config("guild_boss")
    rows: list[dict[str, Any]] = []
    for boss in boss_doc["bosses"]:
        stage_rows: list[dict[str, Any]] = []
        for st in boss["stages"]:
            sno = int(st["stage"])
            max_hp = int(st["stage_max_hp"])
            allow_troops = bool(st.get("allow_troops", True))
            modes: list[tuple[str, str, bool]] = (
                [
                    ("T3_noT", "T3", False),
                    ("T3+T", "T3", True),
                    ("T4_noT", "T4", False),
                    ("T4+T", "T4", True),
                    ("T5+T", "T5", True),
                    ("T6+T", "T6", True),
                ]
                if allow_troops
                else [
                    ("T3", "T3", False),
                    ("T4", "T4", False),
                    ("T5", "T5", False),
                    ("T6", "T6", False),
                ]
            )
            stats_by_mode: dict[str, dict[str, float]] = {}
            for mode_name, spec, with_t in modes:
                dmgs: list[int] = []
                rds: list[int] = []
                wins = 0
                loss_pcts: list[float] = []
                for s in range(seeds):
                    seed = seed_start + sno * 500 + s
                    atk, loadout = _clone_units(spec, seed, with_t)
                    defs = build_scaled_ai_guests(
                        st["guests"],
                        level=int(st["enemy_level"]),
                        stat_scale=float(st.get("stat_scale") or 1.0),
                        hp_scale=float(st.get("hp_scale") or 1.0),
                        rng=random.Random(seed + 40000),
                    )
                    tech = st.get("technology") or {}
                    def_units = build_guest_combatants(
                        defs,
                        "defender",
                        limit=len(defs),
                        stat_bonuses=get_guest_stat_bonuses(tech) if tech else None,
                    )
                    if st.get("troops"):
                        def_units += build_troop_combatants(
                            st["troops"],
                            "defender",
                            tech_levels=resolve_enemy_tech_levels(tech),
                        )
                    assign_agility_based_priorities(atk, def_units)
                    sim = simulate_battle(
                        atk,
                        def_units,
                        rng=random.Random(seed + 70000),
                        seed=seed,
                        travel_seconds=0,
                        config=cfg,
                    )
                    dmg = sum(
                        int(e.get("applied_damage", e.get("damage")) or 0)
                        for e in iter_damage_events(sim.rounds)
                        if e.get("side") == "attacker"
                    )
                    dmgs.append(dmg)
                    rds.append(len(sim.rounds))
                    if sim.winner == "attacker":
                        wins += 1
                    if with_t and loadout:
                        troop_units = [u for u in atk if getattr(u, "kind", None) == "troop"]
                        tot_hp = sum(max(0, int(getattr(u, "max_hp", 0) or 0)) for u in troop_units)
                        rem_hp = sum(max(0, int(getattr(u, "hp", 0) or 0)) for u in troop_units)
                        if tot_hp > 0:
                            loss_pcts.append((tot_hp - rem_hp) * 100.0 / tot_hp)
                avg_d = mean(dmgs)
                stats_by_mode[mode_name] = {
                    "avg_damage": round(avg_d, 1),
                    "hits_to_clear": round(max_hp / avg_d, 1) if avg_d > 0 else 999.0,
                    "avg_rounds": round(mean(rds), 1),
                    "win_rate": round(wins * 100.0 / seeds, 1),
                    "troop_loss_pct": round(mean(loss_pcts), 1) if loss_pcts else 0.0,
                }
            stage_rows.append(
                {
                    "stage": sno,
                    "name": str(st["name"]),
                    "stage_max_hp": max_hp,
                    "allow_troops": allow_troops,
                    "modes": stats_by_mode,
                }
            )
        rows.append({"key": str(boss["key"]), "name": str(boss["name"]), "stages": stage_rows})
    return rows


def render_markdown(trial_rows: list[dict[str, Any]], boss_rows: list[dict[str, Any]], *, seeds: int) -> str:
    lines: list[str] = [
        "# 后期新玩法难度设计仿真报告",
        "",
        f"使用正式战斗引擎与独立内存 SQLite，每格 **{seeds}** 个固定随机种子。",
        "",
        f"## 一、单人演武秘境（{len(trial_rows)} 层）通关胜率表",
        "",
        "- **P1**：3 蓝 Lv35 阵容（[T1, T1, T1]）",
        "- **P2**：中期（[T2, T1, T1]）",
        "- **P3**：中后期（[T3, T2, T1]）",
        "- **P4**：后期主力（[T4, T3, T2]）",
        "- **P5**：毕业玩家（[T5, T4, T3]）",
        "- **P6**：顶配大佬（[T6, T5, T4]）",
        "",
        "| 层数 | 队数 | 关卡名称 | P1 | P2 | P3 | P4 | P5 | P6 |",
        "| --- | ---: | --- | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for row in trial_rows:
        mark = "（首领）" if row["is_boss_floor"] else ""
        t = row["tiers"]
        lines.append(
            f"| F{row['floor']:02d} | {row['required_teams']} | {row['title']}{mark} | "
            + " | ".join(f"{t[k]['win_rate']:.0f}%" for k in ("P1", "P2", "P3", "P4", "P5", "P6"))
            + " |"
        )

    lines.extend(["", "## 二、帮会周常多阶段讨伐（3 套 Boss × 3 阶段）", ""])
    for boss in boss_rows:
        lines.append(f"### {boss['name']}（`{boss['key']}`）")
        lines.append("")
        lines.append("| 阶段 | 阶段血池 | 携兵 | 核心梯度伤害 / 所需刀数 |")
        lines.append("| --- | ---: | :---: | --- |")
        total_t4_hits = 0.0
        for st in boss["stages"]:
            troop_flag = "允许（推荐）" if st["allow_troops"] else "禁止（纯门客）"
            cells = []
            for mname, m in st["modes"].items():
                loss_note = f",战损{m['troop_loss_pct']:.0f}%" if "+" in mname else ""
                cells.append(f"{mname}: **{m['avg_damage']/1000:.1f}k** ({m['hits_to_clear']:.1f}刀{loss_note})")
            t4_key = "T4+T" if st["allow_troops"] else "T4"
            total_t4_hits += st["modes"][t4_key]["hits_to_clear"]
            lines.append(
                f"| 第{st['stage']}阶段·{st['name']} | {st['stage_max_hp']:,} | {troop_flag} | {' / '.join(cells)} |"
            )
        lines.append("")
        lines.append(
            f"- **T4 基准全破总刀数**：约 **{total_t4_hits:.1f} 刀**（10 人活跃帮约 {total_t4_hits / 20:.1f} 天全破，18 人强帮约 {total_t4_hits / 36:.1f} 天全破）。"
        )
        lines.append("")
    return "\n".join(lines) + "\n"


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--seeds", type=int, default=12)
    parser.add_argument("--seed-start", type=int, default=510000)
    parser.add_argument("--md-out", type=str, default="")
    parser.add_argument("--json-out", type=str, default="")
    args = parser.parse_args()

    trial_doc, boss_doc = bootstrap_memory_db()
    trial_rows = simulate_arena_trial(trial_doc, seeds=args.seeds, seed_start=args.seed_start)
    boss_rows = simulate_guild_boss(boss_doc, seeds=args.seeds, seed_start=args.seed_start + 200000)

    md = render_markdown(trial_rows, boss_rows, seeds=args.seeds)
    print(md)
    if args.md_out:
        out_path = ROOT / args.md_out
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(md, encoding="utf-8")
    if args.json_out:
        out_path = ROOT / args.json_out
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(
            json.dumps(
                {"seeds": args.seeds, "arena_trial": trial_rows, "guild_weekly_boss": boss_rows},
                ensure_ascii=False,
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
